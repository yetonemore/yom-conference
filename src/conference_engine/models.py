"""Core data models for the Conference engine."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from urllib.parse import urlparse


class TakeStatus(Enum):
    KEPT = "kept"
    EXCLUDED = "excluded"
    # BL-023: a provider error or timeout produced no expert opinion. Distinct
    # from EXCLUDED, which is a supervisor judgement about a real take.
    FAILED = "failed"
    # A background seat that has not finished. Curation must not keep it.
    PENDING = "pending"


class SessionStatus(Enum):
    SETUP = "setup"
    ACTIVE = "active"
    SUMMARIZING = "summarizing"
    WRAPPED = "wrapped"


class PacketFormat(Enum):
    COMBINED = "combined"
    PER_TAKE = "per_take"


class ContextMode(Enum):
    BLIND = "0"
    PACK = "1"
    LOOKUP = "1.5"
    LIVE_READ = "2a"
    LIVE_WRITE = "2b"


class WritePolicy(Enum):
    NONE = "none"
    DESIGNATED_WRITER = "designated_writer"
    ISOLATED_BRANCHES = "isolated_branches"


class EgressTier(Enum):
    LOCAL_ONLY = "local_only"
    TRUSTED = "trusted"
    EXTERNAL_API = "external_api"


class ContextItemKind(Enum):
    VERBATIM_FILE = "verbatim_file"
    VERBATIM_PASTE = "verbatim_paste"
    SUMMARY = "summary"
    IMAGE_DESC = "image_desc"
    LOOKUP_RESULT = "lookup_result"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


# Neutral label when anonymity is off. `{seat}` and `{name}` are filled in.
DEFAULT_LABEL_FORMAT = "Seat {seat} · {name}"


@dataclass
class Expert:
    seat: int
    alias: str
    model: str
    active: bool = True
    is_chair: bool = False
    # kind defaults to model so every saved session and test loads unchanged.
    kind: str = "model"
    # Non-secret, kind-specific settings (machine_id, surface_id, api_base, timeout).
    options: dict = field(default_factory=dict)

    @property
    def display_name(self) -> str:
        """Name the panel sees when anonymity is off. Never a secret."""
        label = (self.options or {}).get("label")
        if isinstance(label, str) and label.strip():
            return label.strip()
        return self.alias

    @property
    def egress_tier(self) -> EgressTier:
        """Where this seat's traffic leaves the machine. Fail closed.

        An explicit option wins; an unrecognized non-empty value is treated
        as the least trusted tier. Without one: mock is local, gateway is
        trusted, and a model seat is local only when its api_base is an
        http(s) URL on loopback. Everything else is external.
        """
        raw = (self.options or {}).get("egress_tier")
        if raw is not None and raw != "":
            try:
                return EgressTier(str(raw).strip())
            except ValueError:
                return EgressTier.EXTERNAL_API
        kind = self.kind or "model"
        if kind == "mock":
            return EgressTier.LOCAL_ONLY
        if kind == "gateway":
            return EgressTier.TRUSTED
        if kind == "relay":
            # A web-chat relay leaves through a browser the engine cannot
            # audit. Fail closed to the least trusted tier unless the
            # supervisor explicitly set otherwise (checked above).
            return EgressTier.EXTERNAL_API
        api_base = (self.options or {}).get("api_base") or ""
        try:
            parsed = urlparse(str(api_base))
        except ValueError:
            return EgressTier.EXTERNAL_API
        if parsed.scheme in ("http", "https") and (parsed.hostname or "") in {
            "127.0.0.1", "localhost", "::1",
        }:
            return EgressTier.LOCAL_ONLY
        return EgressTier.EXTERNAL_API


@dataclass
class ContextItem:
    id: str = field(default_factory=_new_id)
    kind: ContextItemKind = ContextItemKind.VERBATIM_PASTE
    label: str = ""
    content: str = ""
    source_ref: str = ""
    sha256: str = ""
    untrusted: bool = True
    egress_tags: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utcnow)

    def __post_init__(self) -> None:
        if not self.sha256:
            self.sha256 = hashlib.sha256(self.content.encode("utf-8")).hexdigest()
        self.egress_tags = [str(t).strip().lower() for t in (self.egress_tags or []) if str(t).strip()]


@dataclass
class ContextPack:
    id: str = field(default_factory=_new_id)
    title: str = ""
    items: list[ContextItem] = field(default_factory=list)
    sha256: str = ""
    created_at: str = field(default_factory=_utcnow)
    updated_at: str = field(default_factory=_utcnow)

    def __post_init__(self) -> None:
        if not self.sha256:
            self.recompute_hash()

    def recompute_hash(self) -> str:
        self.sha256 = _pack_hash(self.items, self.title)
        return self.sha256


def _pack_hash(items: list[ContextItem], title: str = "") -> str:
    """Deterministic canonical SHA-256 across title + item metadata + content hashes.

    Item ids and timestamps are excluded so the same content deduplicates
    across packs. Tag order is normalized (sorted) for the same reason.
    The title is part of the hash so dedup never bleeds one session's title
    into another's.
    """
    records = [
        {
            "kind": item.kind.value,
            "label": item.label,
            "source_ref": item.source_ref,
            "sha256": item.sha256,
            "untrusted": bool(item.untrusted),
            "egress_tags": sorted(item.egress_tags or []),
        }
        for item in items
    ]
    canonical = json.dumps(
        {"title": title or "", "items": records},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class NeverSendPolicy:
    blocked_patterns: list[str] = field(default_factory=list)
    blocked_tags_by_tier: dict[str, list[str]] = field(default_factory=lambda: {
        "external_api": ["trusted", "confidential", "private", "local_only", "secret"],
        "trusted": ["confidential", "private", "local_only", "secret"],
        "local_only": ["secret"],
    })
    blocked_seats: list[int] = field(default_factory=list)
    fail_closed: bool = True


@dataclass
class MinuteEntry:
    text: str
    # Seat number only — real aliases are resolved at render time so the
    # packet respects session.anonymity dynamically.
    seat: Optional[int] = None
    # Restricted egress tags carried by the take this entry was extracted
    # from. A lower-trust seat must not receive the entry while tainted.
    restricted_tags: list[str] = field(default_factory=list)


@dataclass
class RoundMinutes:
    round_number: int = 0
    claims: list[MinuteEntry] = field(default_factory=list)
    dissent: list[MinuteEntry] = field(default_factory=list)
    open_questions: list[MinuteEntry] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    source: str = "deterministic"


@dataclass
class Take:
    id: str = field(default_factory=_new_id)
    seat: int = 0
    round_number: int = 0
    content: str = ""
    status: TakeStatus = TakeStatus.KEPT
    timestamp: str = field(default_factory=_utcnow)
    # Telemetry. The packet builder never reads these, so the panel does not
    # see them. supervisor_only holds text the panel must not see, including
    # the original answer when identity was redacted.
    elapsed_s: Optional[float] = None
    dispatch_id: str = ""
    stop_reason: str = ""
    cost: Optional[float] = None
    supervisor_only: str = ""
    # True when the panel copy differs from the original answer.
    identity_redacted: bool = False
    # queued | running | done | failed | cancelled. Empty on a finished inline take.
    run_state: str = ""
    progress: str = ""
    started_at: str = ""
    # Restricted egress tags this seat was exposed to when the take landed
    # (delivered pack items + carried prior takes). Taints later broadcasts.
    restricted_tags_seen: list[str] = field(default_factory=list)
    # Supervisor clearance: a declassified take may cross tiers again.
    declassified: bool = False

    @property
    def anonymous_label(self) -> str:
        return f"Expert {self.seat}"


@dataclass
class CurationAction:
    round_number: int = 0
    keep_seats: list[int] = field(default_factory=list)
    exclude_seats: list[int] = field(default_factory=list)
    excuse_seats: list[int] = field(default_factory=list)
    comment: str = ""
    promote_chair_seat: Optional[int] = None


@dataclass
class Round:
    number: int = 0
    takes: list[Take] = field(default_factory=list)
    curation: Optional[CurationAction] = None
    packet_sent: str = ""
    timestamp: str = field(default_factory=_utcnow)
    minutes: Optional[RoundMinutes] = None
    # Metadata-only egress records: seat, tier, item_id, item_label, action,
    # reason. A matched secret value is never written here.
    egress_audit: list[dict] = field(default_factory=list)

    @property
    def kept_takes(self) -> list[Take]:
        return [t for t in self.takes if t.status == TakeStatus.KEPT]

    @property
    def failed_takes(self) -> list[Take]:
        return [t for t in self.takes if t.status == TakeStatus.FAILED]


@dataclass
class ChairSynthesis:
    """One explicit chair synthesis run (BL-018). Supervisor-facing only.

    ``status``: "" | queued | running | awaiting_relay | done | failed |
    cancelled. The content is never broadcast to peer seats; the stenographer
    scrubs it with the session's Never Send policy before it reaches disk.
    """

    chair_seat: int = 0
    chair_alias: str = ""
    chair_model: str = ""
    chair_kind: str = "model"
    run_id: str = field(default_factory=_new_id)
    content: str = ""
    supervisor_only: str = ""
    status: str = ""
    error: str = ""
    instructions: str = ""
    elapsed_s: Optional[float] = None
    dispatch_id: str = ""
    stop_reason: str = ""
    # Metadata only — never a matched secret value.
    egress_audit: list[dict] = field(default_factory=list)
    created_at: str = field(default_factory=_utcnow)
    completed_at: str = ""

    @property
    def is_done(self) -> bool:
        return self.status == "done" and bool(self.content.strip())


@dataclass
class SessionTemplate:
    """Slice B: a reusable session recipe. Stored as JSON in the templates
    table; ``is_builtin`` marks the four seeded starters (still editable)."""

    id: str
    name: str
    description: str = ""
    context_mode: ContextMode = ContextMode.BLIND
    write_policy: WritePolicy = WritePolicy.NONE
    opening_preamble: str = ""
    procedure_rules: str = ""
    default_panel: list[dict] = field(default_factory=list)
    secretary_default: str = ""
    chair_default: str = ""
    anonymity_default: bool = True
    max_rounds: int = 10
    verbatim_rounds: int = 2
    per_seat_timeout_s: Optional[float] = None
    packet_format: PacketFormat = PacketFormat.COMBINED
    never_redact: list[str] = field(default_factory=list)
    never_send: list[str] = field(default_factory=list)
    output_artifact_template: str = ""
    is_builtin: bool = False
    created_at: str = field(default_factory=_utcnow)
    updated_at: str = field(default_factory=_utcnow)


@dataclass
class Session:
    id: str = field(default_factory=_new_id)
    prompt: str = ""
    status: SessionStatus = SessionStatus.SETUP
    anonymity: bool = True
    packet_format: PacketFormat = PacketFormat.COMBINED
    max_rounds: int = 10
    verbatim_rounds: int = 2
    experts: list[Expert] = field(default_factory=list)
    rounds: list[Round] = field(default_factory=list)
    chair_seat: Optional[int] = None
    created_at: str = field(default_factory=_utcnow)
    # Each anonymity toggle between rounds. The minutes quote this list.
    anonymity_log: list = field(default_factory=list)
    # Used when anonymity is off. `{seat}` / `{n}` and `{name}`.
    label_format: str = DEFAULT_LABEL_FORMAT
    context_mode: ContextMode = ContextMode.BLIND
    write_policy: WritePolicy = WritePolicy.NONE
    context_pack_id: Optional[str] = None
    never_send: NeverSendPolicy = field(default_factory=NeverSendPolicy)
    never_redact: list[str] = field(default_factory=list)
    # Slice B: template provenance and per-session procedure text. All
    # defaulted so every saved session loads unchanged.
    template_id: Optional[str] = None
    opening_preamble: str = ""
    procedure_rules: str = ""
    secretary_default: str = ""
    output_artifact_template: str = ""
    # Slice C: the one chair synthesis run for this session. None until the
    # supervisor explicitly asks for it — SUMMARIZING never auto-calls a chair.
    chair_synthesis: Optional[ChairSynthesis] = None

    def answer_label(self, seat: int) -> str:
        """Neutral label for one answer. No seat is asked to name itself."""
        expert = self.get_expert_by_seat(seat)
        name = expert.display_name if expert else f"Seat {seat}"
        template = self.label_format or DEFAULT_LABEL_FORMAT
        try:
            return template.format(seat=seat, n=seat, name=name)
        except (IndexError, KeyError, ValueError):
            return DEFAULT_LABEL_FORMAT.format(seat=seat, n=seat, name=name)

    @property
    def current_round_number(self) -> int:
        return len(self.rounds)

    @property
    def active_experts(self) -> list[Expert]:
        return [e for e in self.experts if e.active]

    @property
    def at_round_cap(self) -> bool:
        return self.current_round_number >= self.max_rounds

    def get_expert_by_seat(self, seat: int) -> Optional[Expert]:
        for e in self.experts:
            if e.seat == seat:
                return e
        return None

    def context_window(self, rounds: Optional[list[Round]] = None) -> tuple[list[Round], list[Round]]:
        """Split rounds into (older, verbatim) per the D4 context policy.

        The last ``verbatim_rounds`` rounds are carried in full; everything
        before them is compressed to counts and supervisor directives. Single
        source of truth for the packet builder and the stenographer's minutes —
        BL-017 was the two of them disagreeing about what "last N" means.
        ``rounds`` overrides the source list (e.g. only completed rounds).
        """
        source = self.rounds if rounds is None else rounds
        verbatim_n = max(0, self.verbatim_rounds)
        split = max(0, len(source) - verbatim_n)
        return source[:split], source[split:]
