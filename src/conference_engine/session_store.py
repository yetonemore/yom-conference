"""Session state persistence — SQLite for working state (gitignored per D9)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from conference_engine.models import (
    DEFAULT_LABEL_FORMAT,
    ChairSynthesis,
    ContextItem,
    ContextItemKind,
    ContextMode,
    ContextPack,
    CurationAction,
    Expert,
    MinuteEntry,
    NeverSendPolicy,
    PacketFormat,
    Round,
    RoundMinutes,
    Session,
    SessionStatus,
    SessionTemplate,
    Take,
    TakeStatus,
    WritePolicy,
    _new_id,
    _utcnow,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

CONTEXT_PACKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS context_packs (
    id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_context_packs_sha256 ON context_packs(sha256);
"""

# Sign-in state. Only hashes are stored. A restart reads the same rows.
AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_sessions (
    id_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS unlock_codes (
    code_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
"""

# Slice B: session templates and picker preferences. Same gitignored database
# as sessions — working state, never committed.
TEMPLATES_SCHEMA = """
CREATE TABLE IF NOT EXISTS templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

PICKER_PREFS_SCHEMA = """
CREATE TABLE IF NOT EXISTS picker_prefs (
    key TEXT PRIMARY KEY,
    favorite INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


class SessionStore:
    """SQLite-backed session persistence. File is gitignored per D9.

    Thread-safe: uses check_same_thread=False so FastAPI worker threads
    can share the connection (carry-forward fix from Phase 1 gate).
    """

    def __init__(self, db_path: str = "sessions/conference.db",
                 locks: Optional["SessionLocks"] = None):
        self.locks = locks
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        # BL-015: WAL + busy timeout harden the storage layer against writer
        # contention (a second process, a stray thread). It does NOT fix the
        # read-modify-write lost update in the request path — SessionLocks does.
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute(SCHEMA)
        self._conn.executescript(AUTH_SCHEMA)
        self._conn.executescript(CONTEXT_PACKS_SCHEMA)
        self._conn.executescript(TEMPLATES_SCHEMA)
        self._conn.executescript(PICKER_PREFS_SCHEMA)
        self._conn.commit()
        # One re-entrant lock guards every use of the shared connection, so a
        # worker thread's session write can never interleave with an auth
        # write mid-statement (A-10). Re-entrant: auth helpers call each other.
        self._db_lock = threading.RLock()
        self._auth_lock = self._db_lock

    @property
    def journal_mode(self) -> str:
        """Active SQLite journal mode (``wal`` on a normal on-disk database)."""
        with self._db_lock:
            return self._conn.execute("PRAGMA journal_mode;").fetchone()[0].lower()

    def save(self, session: Session) -> None:
        data = _serialize_session(session)
        with self._db_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO sessions (id, data, updated_at) "
                "VALUES (?, ?, datetime('now'))",
                (session.id, data),
            )
            self._conn.commit()

    def load(self, session_id: str) -> Optional[Session]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT data FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        return _deserialize_session(row[0])

    def list_sessions(self) -> list[str]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT id FROM sessions ORDER BY updated_at DESC"
            ).fetchall()
        return [r[0] for r in rows]

    def delete(self, session_id: str) -> None:
        with self._db_lock:
            self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self._conn.commit()
        # S6: a deleted session must not leave its lock in the process forever.
        if self.locks is not None:
            self.locks.evict(session_id)

    # --- Context packs (Slice A) ---

    def save_pack(self, pack: ContextPack) -> None:
        with self._db_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO context_packs (id, sha256, data, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (pack.id, pack.sha256, _serialize_pack(pack), pack.created_at, pack.updated_at),
            )
            self._conn.commit()

    def load_pack(self, pack_id: str) -> Optional[ContextPack]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT data FROM context_packs WHERE id = ?", (pack_id,)
            ).fetchone()
        if row is None:
            return None
        return _deserialize_pack(row[0])

    def find_pack_by_sha256(self, sha256: str) -> Optional[ContextPack]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT data FROM context_packs WHERE sha256 = ? "
                "ORDER BY created_at ASC LIMIT 1", (sha256,)
            ).fetchone()
        if row is None:
            return None
        return _deserialize_pack(row[0])

    def list_packs(self) -> list[ContextPack]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT data FROM context_packs ORDER BY updated_at DESC"
            ).fetchall()
        return [_deserialize_pack(r[0]) for r in rows]

    def delete_pack(self, pack_id: str) -> None:
        with self._db_lock:
            self._conn.execute("DELETE FROM context_packs WHERE id = ?", (pack_id,))
            self._conn.commit()

    # --- Session templates (Slice B) ---

    def save_template(self, template: SessionTemplate) -> None:
        with self._db_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO templates (id, name, data, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (template.id, template.name, _serialize_template(template),
                 template.created_at, template.updated_at),
            )
            self._conn.commit()

    def load_template(self, template_id: str) -> Optional[SessionTemplate]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT data FROM templates WHERE id = ?", (template_id,)
            ).fetchone()
        if row is None:
            return None
        return _deserialize_template(row[0])

    def list_templates(self) -> list[SessionTemplate]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT data FROM templates ORDER BY name COLLATE NOCASE ASC"
            ).fetchall()
        return [_deserialize_template(r[0]) for r in rows]

    def delete_template(self, template_id: str) -> None:
        with self._db_lock:
            self._conn.execute("DELETE FROM templates WHERE id = ?", (template_id,))
            self._conn.commit()

    # --- Picker preferences (Slice B) ---

    MAX_PICKER_PREFS = 500

    def get_picker_prefs(self) -> dict[str, dict]:
        """{key: {"favorite": bool, "hidden": bool}} for every stored key."""
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT key, favorite, hidden FROM picker_prefs"
            ).fetchall()
        return {
            r[0]: {"favorite": bool(r[1]), "hidden": bool(r[2])} for r in rows
        }

    def set_picker_pref(self, key: str, *, favorite: Optional[bool] = None,
                        hidden: Optional[bool] = None) -> None:
        """Upsert one key's flags. Prunes default (0,0) rows and caps total keys."""
        with self._db_lock:
            row = self._conn.execute(
                "SELECT favorite, hidden FROM picker_prefs WHERE key = ?", (key,)
            ).fetchone()
            fav = bool(row[0]) if row else False
            hid = bool(row[1]) if row else False
            if favorite is not None:
                fav = bool(favorite)
            if hidden is not None:
                hid = bool(hidden)
            if not fav and not hid:
                self._conn.execute("DELETE FROM picker_prefs WHERE key = ?", (key,))
                self._conn.commit()
                return
            if row is None:
                count = self._conn.execute(
                    "SELECT COUNT(*) FROM picker_prefs"
                ).fetchone()[0]
                if count >= self.MAX_PICKER_PREFS:
                    raise ValueError(
                        f"Picker preferences cap reached ({self.MAX_PICKER_PREFS})."
                    )
            self._conn.execute(
                "INSERT OR REPLACE INTO picker_prefs (key, favorite, hidden, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (key, int(fav), int(hid), _utcnow()),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._db_lock:
            self._conn.close()

    def put_auth_session(self, id_hash: str, expires_at: float, now: float) -> None:
        """Remember a hashed browser session. Expired rows are removed."""
        with self._auth_lock:
            self._delete_expired_auth_locked(now)
            self._conn.execute(
                "INSERT OR REPLACE INTO auth_sessions (id_hash, expires_at) VALUES (?, ?)",
                (id_hash, expires_at),
            )
            self._conn.commit()

    def auth_session_live(self, id_hash: str, now: float) -> bool:
        """True when this hash is unexpired. Access deletes expired rows."""
        with self._auth_lock:
            row = self._conn.execute(
                "SELECT expires_at FROM auth_sessions WHERE id_hash = ?",
                (id_hash,),
            ).fetchone()
            self._delete_expired_auth_locked(now)
            self._conn.commit()
            if row is None or row[0] <= now:
                return False
            return True

    def put_unlock_code(self, code_hash: str, expires_at: float, now: float) -> None:
        """Store a hashed single-use unlock code. The raw code is not kept."""
        with self._auth_lock:
            self._delete_expired_auth_locked(now)
            self._conn.execute(
                "INSERT OR REPLACE INTO unlock_codes (code_hash, expires_at, used) "
                "VALUES (?, ?, 0)",
                (code_hash, expires_at),
            )
            self._conn.commit()

    def unlock_code_status(self, code_hash: str, now: float) -> str:
        """``live``, ``used``, ``expired``, or ``missing``. Does not spend it."""
        with self._auth_lock:
            row = self._conn.execute(
                "SELECT expires_at, used FROM unlock_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if row is None:
                self._delete_expired_auth_locked(now)
                self._conn.commit()
                return "missing"
            expires_at, used = row
            if expires_at <= now:
                self._delete_expired_auth_locked(now)
                self._conn.commit()
                return "expired"
            self._delete_expired_auth_locked(now)
            self._conn.commit()
            return "used" if used else "live"

    def consume_unlock_code(self, code_hash: str, now: float) -> bool:
        """Mark one live code used. A second call returns False."""
        with self._auth_lock:
            cursor = self._conn.execute(
                "UPDATE unlock_codes SET used = 1 "
                "WHERE code_hash = ? AND used = 0 AND expires_at > ?",
                (code_hash, now),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def _delete_expired_auth_locked(self, now: float) -> None:
        self._conn.execute(
            "DELETE FROM auth_sessions WHERE expires_at <= ?", (now,)
        )
        self._conn.execute(
            "DELETE FROM unlock_codes WHERE expires_at <= ?", (now,)
        )


class SessionLocks:
    """Per-session ``asyncio.Lock`` registry (BL-015 / C1).

    ``SessionStore.save`` serializes the whole session and does INSERT OR
    REPLACE, so the load → mutate → save cycle is a read-modify-write. Two
    overlapping requests for the same session both read the old state and the
    second save discards the first one's round — dropping a round *after*
    paying for the expert calls that produced it.

    Callers take the lock **before the load** and hold it until after the save.
    Locking only ``save()`` does not fix the race.

    Scope: this covers concurrent tasks on one event loop, which is the web
    request path. It is not a cross-process lock — a second `conference serve`
    against the same database is out of scope for v1.
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        # Ids whose lock should disappear once nobody holds it (wrap / delete).
        self._doomed: set[str] = set()

    def get(self, session_id: str) -> asyncio.Lock:
        """Lock for this session id, created on first use.

        Safe without its own mutex: there is no ``await`` between the lookup
        and the insert, so no other task can interleave here.
        """
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    def evict(self, session_id: str) -> None:
        """Drop the lock for a wrapped or deleted session (review S6).

        If a request still holds the lock, it is removed as soon as that
        holder releases it. Evicting a held lock immediately would let the
        next request run beside the one still inside the critical section.
        """
        self._doomed.add(session_id)
        self._drop_if_ready(session_id)

    def _drop_if_ready(self, session_id: str) -> None:
        if session_id not in self._doomed:
            return
        lock = self._locks.get(session_id)
        if lock is not None and lock.locked():
            return
        self._locks.pop(session_id, None)
        self._doomed.discard(session_id)

    @asynccontextmanager
    async def hold(self, session_id: str):
        """Acquire the session lock and apply a pending eviction on release."""
        lock = self.get(session_id)
        try:
            async with lock:
                yield
        finally:
            self._drop_if_ready(session_id)

    def __len__(self) -> int:
        return len(self._locks)


def _serialize_session(session: Session) -> str:
    return json.dumps({
        "id": session.id,
        "prompt": session.prompt,
        "status": session.status.value,
        "anonymity": session.anonymity,
        "packet_format": session.packet_format.value,
        "max_rounds": session.max_rounds,
        "verbatim_rounds": session.verbatim_rounds,
        "chair_seat": session.chair_seat,
        "created_at": session.created_at,
        "anonymity_log": list(session.anonymity_log or []),
        "label_format": session.label_format,
        "context_mode": session.context_mode.value,
        "write_policy": session.write_policy.value,
        "context_pack_id": session.context_pack_id,
        "never_send": _serialize_never_send(session.never_send),
        "never_redact": list(session.never_redact or []),
        "template_id": session.template_id,
        "opening_preamble": session.opening_preamble,
        "procedure_rules": session.procedure_rules,
        "secretary_default": session.secretary_default,
        "output_artifact_template": session.output_artifact_template,
        "chair_synthesis": (
            _serialize_chair_synthesis(session.chair_synthesis)
            if session.chair_synthesis is not None else None
        ),
        "experts": [
            {"seat": e.seat, "alias": e.alias, "model": e.model,
             "active": e.active, "is_chair": e.is_chair,
             "kind": e.kind, "options": dict(e.options or {})}
            for e in session.experts
        ],
        "rounds": [
            {
                "number": r.number,
                "timestamp": r.timestamp,
                "packet_sent": r.packet_sent,
                "takes": [
                    {"id": t.id, "seat": t.seat, "round_number": t.round_number,
                     "content": t.content, "status": t.status.value,
                     "timestamp": t.timestamp,
                     "elapsed_s": t.elapsed_s, "dispatch_id": t.dispatch_id,
                     "stop_reason": t.stop_reason, "cost": t.cost,
                     "supervisor_only": t.supervisor_only,
                     "identity_redacted": bool(t.identity_redacted),
                     "run_state": t.run_state, "progress": t.progress,
                     "started_at": t.started_at,
                     "restricted_tags_seen": list(t.restricted_tags_seen or []),
                     "declassified": bool(t.declassified)}
                    for t in r.takes
                ],
                "curation": _serialize_curation(r.curation) if r.curation else None,
                "minutes": _serialize_minutes(r.minutes) if r.minutes else None,
                "egress_audit": [dict(a) for a in (r.egress_audit or [])],
            }
            for r in session.rounds
        ],
    })


def _serialize_curation(c: CurationAction) -> dict:
    return {
        "round_number": c.round_number,
        "keep_seats": c.keep_seats,
        "exclude_seats": c.exclude_seats,
        "excuse_seats": c.excuse_seats,
        "comment": c.comment,
        "promote_chair_seat": c.promote_chair_seat,
    }


def _serialize_chair_synthesis(cs: ChairSynthesis) -> dict:
    return {
        "chair_seat": cs.chair_seat,
        "chair_alias": cs.chair_alias,
        "chair_model": cs.chair_model,
        "chair_kind": cs.chair_kind,
        "run_id": cs.run_id,
        "content": cs.content,
        "supervisor_only": cs.supervisor_only,
        "status": cs.status,
        "error": cs.error,
        "instructions": cs.instructions,
        "elapsed_s": cs.elapsed_s,
        "dispatch_id": cs.dispatch_id,
        "stop_reason": cs.stop_reason,
        "egress_audit": [dict(a) for a in (cs.egress_audit or [])],
        "created_at": cs.created_at,
        "completed_at": cs.completed_at,
    }


def _deserialize_chair_synthesis(raw) -> Optional[ChairSynthesis]:
    """Legacy rows carry no chair_synthesis key; those sessions load as None."""
    if not isinstance(raw, dict):
        return None
    elapsed = raw.get("elapsed_s")
    return ChairSynthesis(
        chair_seat=int(raw.get("chair_seat") or 0),
        chair_alias=str(raw.get("chair_alias") or ""),
        chair_model=str(raw.get("chair_model") or ""),
        chair_kind=str(raw.get("chair_kind") or "model"),
        run_id=str(raw.get("run_id") or ""),
        content=str(raw.get("content") or ""),
        supervisor_only=str(raw.get("supervisor_only") or ""),
        status=str(raw.get("status") or ""),
        error=str(raw.get("error") or ""),
        instructions=str(raw.get("instructions") or ""),
        elapsed_s=float(elapsed) if isinstance(elapsed, (int, float)) else None,
        dispatch_id=str(raw.get("dispatch_id") or ""),
        stop_reason=str(raw.get("stop_reason") or ""),
        egress_audit=[dict(a) for a in (raw.get("egress_audit") or []) if isinstance(a, dict)],
        created_at=str(raw.get("created_at") or "") or _utcnow(),
        completed_at=str(raw.get("completed_at") or ""),
    )


def _deserialize_session(raw: str) -> Session:
    d = json.loads(raw)
    session = Session(
        id=d["id"],
        prompt=d["prompt"],
        status=SessionStatus(d["status"]),
        anonymity=d["anonymity"],
        packet_format=PacketFormat(d["packet_format"]),
        max_rounds=d["max_rounds"],
        verbatim_rounds=d["verbatim_rounds"],
        chair_seat=d.get("chair_seat"),
        created_at=d["created_at"],
        anonymity_log=list(d.get("anonymity_log") or []),
        label_format=str(d.get("label_format") or DEFAULT_LABEL_FORMAT),
        context_mode=_enum_or(ContextMode, d.get("context_mode"), ContextMode.BLIND),
        write_policy=_enum_or(WritePolicy, d.get("write_policy"), WritePolicy.NONE),
        context_pack_id=d.get("context_pack_id"),
        never_send=_deserialize_never_send(d.get("never_send")),
        never_redact=[str(p) for p in (d.get("never_redact") or [])],
        template_id=d.get("template_id"),
        opening_preamble=str(d.get("opening_preamble") or ""),
        procedure_rules=str(d.get("procedure_rules") or ""),
        secretary_default=str(d.get("secretary_default") or ""),
        output_artifact_template=str(d.get("output_artifact_template") or ""),
        chair_synthesis=_deserialize_chair_synthesis(d.get("chair_synthesis")),
    )
    session.experts = [
        Expert(seat=e["seat"], alias=e["alias"], model=e["model"],
               active=e["active"], is_chair=e["is_chair"],
               kind=e.get("kind", "model"), options=dict(e.get("options") or {}))
        for e in d["experts"]
    ]
    session.rounds = [
        Round(
            number=r["number"],
            timestamp=r["timestamp"],
            packet_sent=r["packet_sent"],
            takes=[
                Take(id=t["id"], seat=t["seat"], round_number=t["round_number"],
                     content=t["content"], status=TakeStatus(t["status"]),
                     timestamp=t["timestamp"],
                     elapsed_s=t.get("elapsed_s"),
                     dispatch_id=t.get("dispatch_id", ""),
                     stop_reason=t.get("stop_reason", ""),
                     cost=t.get("cost"),
                     supervisor_only=t.get("supervisor_only", ""),
                     identity_redacted=bool(t.get("identity_redacted", False)),
                     run_state=t.get("run_state", ""),
                     progress=t.get("progress", ""),
                     started_at=t.get("started_at", ""),
                     restricted_tags_seen=[str(x) for x in (t.get("restricted_tags_seen") or [])],
                     declassified=bool(t.get("declassified", False)))
                for t in r["takes"]
            ],
            curation=_deserialize_curation(r["curation"]) if r.get("curation") else None,
            minutes=_deserialize_minutes(r.get("minutes")),
            egress_audit=[dict(a) for a in (r.get("egress_audit") or []) if isinstance(a, dict)],
        )
        for r in d["rounds"]
    ]
    return session


def _enum_or(enum_cls, value, default):
    """Legacy rows carry no value; an unknown value falls back to the default."""
    if value is None or value == "":
        return default
    try:
        return enum_cls(value)
    except ValueError:
        return default


def _serialize_never_send(policy: NeverSendPolicy) -> dict:
    return {
        "blocked_patterns": list(policy.blocked_patterns or []),
        "blocked_tags_by_tier": {
            str(tier): list(tags or [])
            for tier, tags in (policy.blocked_tags_by_tier or {}).items()
        },
        "blocked_seats": list(policy.blocked_seats or []),
        "fail_closed": bool(policy.fail_closed),
    }


def _deserialize_never_send(d: Optional[dict]) -> NeverSendPolicy:
    if not isinstance(d, dict):
        return NeverSendPolicy()
    default_tags = NeverSendPolicy().blocked_tags_by_tier
    tags = d.get("blocked_tags_by_tier")
    return NeverSendPolicy(
        blocked_patterns=[str(p) for p in (d.get("blocked_patterns") or [])],
        blocked_tags_by_tier=(
            {str(k): [str(t) for t in (v or [])] for k, v in tags.items()}
            if isinstance(tags, dict) else default_tags
        ),
        blocked_seats=[int(s) for s in (d.get("blocked_seats") or [])],
        # A null/absent flag must fail CLOSED, not coerce to False (A-10).
        fail_closed=True if d.get("fail_closed") is None else bool(d.get("fail_closed")),
    )


def _serialize_minutes(minutes: RoundMinutes) -> dict:
    def entries(items: list[MinuteEntry]) -> list[dict]:
        return [
            {"text": e.text, "seat": e.seat,
             "restricted_tags": list(e.restricted_tags or [])}
            for e in items
        ]

    return {
        "round_number": minutes.round_number,
        "claims": entries(minutes.claims),
        "dissent": entries(minutes.dissent),
        "open_questions": entries(minutes.open_questions),
        "decisions": list(minutes.decisions or []),
        "source": minutes.source,
    }


def _deserialize_minutes(d: Optional[dict]) -> Optional[RoundMinutes]:
    if not isinstance(d, dict):
        return None

    def entries(key: str) -> list[MinuteEntry]:
        out: list[MinuteEntry] = []
        for item in d.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                seat = item.get("seat")
                out.append(MinuteEntry(
                    text=item["text"],
                    seat=int(seat) if isinstance(seat, int) else None,
                    restricted_tags=[str(x) for x in (item.get("restricted_tags") or [])],
                ))
        return out

    return RoundMinutes(
        round_number=int(d.get("round_number") or 0),
        claims=entries("claims"),
        dissent=entries("dissent"),
        open_questions=entries("open_questions"),
        decisions=[str(s) for s in (d.get("decisions") or [])],
        source=str(d.get("source") or "deterministic"),
    )


def _serialize_pack(pack: ContextPack) -> str:
    return json.dumps({
        "id": pack.id,
        "title": pack.title,
        "sha256": pack.sha256,
        "created_at": pack.created_at,
        "updated_at": pack.updated_at,
        "items": [
            {
                "id": item.id,
                "kind": item.kind.value,
                "label": item.label,
                "content": item.content,
                "source_ref": item.source_ref,
                "sha256": item.sha256,
                "untrusted": bool(item.untrusted),
                "egress_tags": list(item.egress_tags or []),
                "created_at": item.created_at,
            }
            for item in pack.items
        ],
    })


def _deserialize_pack(raw: str) -> ContextPack:
    d = json.loads(raw)
    items = [
        ContextItem(
            id=item.get("id") or _new_id(),
            kind=_enum_or(ContextItemKind, item.get("kind"), ContextItemKind.VERBATIM_PASTE),
            label=item.get("label", ""),
            content=item.get("content", ""),
            source_ref=item.get("source_ref", ""),
            sha256=item.get("sha256", ""),
            untrusted=bool(item.get("untrusted", True)),
            egress_tags=list(item.get("egress_tags") or []),
            created_at=item.get("created_at") or _utcnow(),
        )
        for item in d.get("items") or []
    ]
    pack = ContextPack(
        id=d["id"],
        title=d.get("title", ""),
        items=items,
        sha256=d.get("sha256", ""),
        created_at=d.get("created_at") or _utcnow(),
        updated_at=d.get("updated_at") or _utcnow(),
    )
    if not pack.sha256:
        pack.recompute_hash()
    return pack


def _deserialize_curation(d: dict) -> CurationAction:
    return CurationAction(
        round_number=d["round_number"],
        keep_seats=d.get("keep_seats", []),
        exclude_seats=d.get("exclude_seats", []),
        excuse_seats=d.get("excuse_seats", []),
        comment=d.get("comment", ""),
        promote_chair_seat=d.get("promote_chair_seat"),
    )


def _serialize_template(t: SessionTemplate) -> str:
    return json.dumps({
        "id": t.id,
        "name": t.name,
        "description": t.description,
        "context_mode": t.context_mode.value,
        "write_policy": t.write_policy.value,
        "opening_preamble": t.opening_preamble,
        "procedure_rules": t.procedure_rules,
        "default_panel": [dict(s) for s in (t.default_panel or [])],
        "secretary_default": t.secretary_default,
        "chair_default": t.chair_default,
        "anonymity_default": bool(t.anonymity_default),
        "max_rounds": t.max_rounds,
        "verbatim_rounds": t.verbatim_rounds,
        "per_seat_timeout_s": t.per_seat_timeout_s,
        "packet_format": t.packet_format.value,
        "never_redact": list(t.never_redact or []),
        "never_send": list(t.never_send or []),
        "output_artifact_template": t.output_artifact_template,
        "is_builtin": bool(t.is_builtin),
        "created_at": t.created_at,
        "updated_at": t.updated_at,
    })


def _deserialize_template(raw: str) -> SessionTemplate:
    d = json.loads(raw)
    timeout = d.get("per_seat_timeout_s")
    return SessionTemplate(
        id=d["id"],
        name=d["name"],
        description=str(d.get("description") or ""),
        context_mode=_enum_or(ContextMode, d.get("context_mode"), ContextMode.BLIND),
        write_policy=_enum_or(WritePolicy, d.get("write_policy"), WritePolicy.NONE),
        opening_preamble=str(d.get("opening_preamble") or ""),
        procedure_rules=str(d.get("procedure_rules") or ""),
        default_panel=[dict(s) for s in (d.get("default_panel") or []) if isinstance(s, dict)],
        secretary_default=str(d.get("secretary_default") or ""),
        chair_default=str(d.get("chair_default") or ""),
        anonymity_default=bool(d.get("anonymity_default", True)),
        max_rounds=int(d.get("max_rounds", 10)),
        verbatim_rounds=int(d.get("verbatim_rounds", 2)),
        per_seat_timeout_s=float(timeout) if timeout is not None else None,
        packet_format=_enum_or(PacketFormat, d.get("packet_format"), PacketFormat.COMBINED),
        never_redact=[str(x) for x in (d.get("never_redact") or [])],
        never_send=[str(x) for x in (d.get("never_send") or [])],
        output_artifact_template=str(d.get("output_artifact_template") or ""),
        is_builtin=bool(d.get("is_builtin", False)),
        created_at=d.get("created_at") or _utcnow(),
        updated_at=d.get("updated_at") or _utcnow(),
    )
