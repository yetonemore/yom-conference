"""Stenographer — Phase 3.

Non-participant system role (SPEC §1). Compiles the durable markdown record of
a conference session into the repo working tree:

  * transcript   — verbatim takes, attributed (supervisor-facing)
  * minutes      — rolling minutes with D4 compression (older rounds summarized,
                   last `verbatim_rounds` rounds excerpted)
  * decisions    — decisions & directives log (chair, excuse, comment, wrap)
  * attribution  — number↔author map, correct under excuse/promote events

Design rules (brief §2 red lines / SPEC §6):
  * The stenographer **only writes files** — it never runs git. Committing the
    artifact set remains a human action in v1.
  * Live working state (SQLite, tokens) stays machine-local/gitignored; these
    markdown artifacts land under `artifacts_dir` (default `logs/minutes/`,
    which is tracked). NB: the dir must not be named `sessions/` — the repo's
    bulk-shield .gitignore ignores any `sessions/` path (live SQLite state).
  * Anonymity is an expert-facing concern (packets). These artifacts are the
    supervisor record, so they are attributed; the attribution map records both
    the anonymous label and the real author so the mapping is auditable.

Filenames use this shape:

    Session_<sessionid>_<MachineAlias>_YYYY-MM-DD_HHMM[-suffix].md

The session's `created_at` is used for the timestamp so regenerating the record
overwrites the same files rather than accumulating duplicates.
"""

from __future__ import annotations

import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from conference_engine.context_pack import (
    extract_deterministic_minutes,
    filter_text_for_seat,
    render_round_minutes,
)
from conference_engine.models import (
    ContextPack,
    Expert,
    Round,
    Session,
    TakeStatus,
)

# Synthetic local seat for record scrubbing. blocked_patterns are global, so
# the tier only shapes the (discarded) audit metadata.
_RECORD_EXPERT = Expert(seat=0, alias="record", model="mock/test")


def _scrub_never_send(text: str, session: Session) -> str:
    """Fail-closed blocked_patterns redaction for the durable record (A-09).

    The markdown artifacts are git-tracked; a secret pasted into the prompt,
    a take, or a directive must not land in them either.
    """
    if not text or not session.never_send or not session.never_send.blocked_patterns:
        return text
    out, _audit = filter_text_for_seat(
        text, session.never_send, _RECORD_EXPERT, scope="record",
    )
    return out


def _machine_alias() -> str:
    """Machine alias for filenames. Override with CONFERENCE_MACHINE; default local."""
    return os.environ.get("CONFERENCE_MACHINE", "local")


def _stamp_from_session(session: Session) -> str:
    """`YYYY-MM-DD_HHMM` derived from session.created_at (stable per session)."""
    try:
        dt = datetime.fromisoformat(session.created_at)
    except (ValueError, TypeError):
        # BL-026: datetime.utcnow() is deprecated in 3.12 and returns a naive
        # datetime; the timezone-aware form matches models._utcnow().
        dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d_%H%M")


def artifact_stem(session: Session, machine: Optional[str] = None) -> str:
    """Policy-50 filename stem for this session's artifact set."""
    machine = machine or _machine_alias()
    return f"Session_{session.id}_{machine}_{_stamp_from_session(session)}"


# --- Attribution / event helpers -------------------------------------------


def _events(session: Session) -> list[str]:
    """Reconstruct excuse/promote events from per-round curation (chronological)."""
    events: list[str] = []
    for rnd in session.rounds:
        cur = rnd.curation
        if not cur:
            continue
        for seat in cur.excuse_seats:
            expert = session.get_expert_by_seat(seat)
            alias = expert.alias if expert else f"seat-{seat}"
            events.append(f"Round {rnd.number}: seat {seat} ({alias}) excused.")
        if cur.promote_chair_seat is not None:
            seat = cur.promote_chair_seat
            expert = session.get_expert_by_seat(seat)
            alias = expert.alias if expert else f"seat-{seat}"
            events.append(
                f"Round {rnd.number}: seat {seat} ({alias}) promoted to chair."
            )
    events.extend(_anonymity_notes(session))
    return events


def _anonymity_notes(session: Session) -> list[str]:
    """One line per toggle. Empty when the switch was never moved."""
    notes: list[str] = []
    for entry in session.anonymity_log or []:
        if not isinstance(entry, dict):
            continue
        state = "ON" if entry.get("on") else "OFF"
        notes.append(
            f"Anonymity {state} after round {entry.get('after_round')} "
            f"({entry.get('at')})."
        )
    return notes


def _take_status_label(status: TakeStatus) -> str:
    # BL-023 follow-through: FAILED must surface as FAILED. Collapsing it into
    # EXCLUDED records a provider timeout as a supervisor judgement — the same
    # false claim e09343a removed from the minutes (QDR review 2026-07-25).
    return status.value.upper()


# --- Context & egress metadata (Slice A) ------------------------------------


_MODE_LABELS = {
    "0": "0 — Blind / Pure",
    "1": "1 — Context Pack",
    "1.5": "1.5 — Pack + Lookups",
    "2a": "2a — Live read/probe",
    "2b": "2b — Live write",
}


def _context_egress_lines(session: Session, pack: Optional[ContextPack]) -> list[str]:
    """Metadata-only context/egress section. Never dumps item bodies or the
    Never Send phrases themselves (those are the secrets being guarded)."""
    lines = [
        "## Context & Egress",
        "",
        f"- **Context mode:** {_MODE_LABELS.get(session.context_mode.value, session.context_mode.value)}",
        f"- **Write policy:** {session.write_policy.value}",
    ]
    if pack is not None:
        safe_title = _scrub_never_send(pack.title, session) if pack.title else ""
        title_part = f" · {safe_title}" if safe_title else ""
        lines.append(
            f"- **Context pack:** `{pack.id}`{title_part} (sha256 `{pack.sha256[:12]}`) — "
            f"{len(pack.items)} item(s)"
        )
        for item in pack.items:
            tags = ", ".join(item.egress_tags) if item.egress_tags else "—"
            trust = "untrusted" if item.untrusted else "trusted"
            safe_label = _scrub_never_send(item.label, session) if item.label else "(unlabelled)"
            lines.append(
                f"  - {safe_label} · {item.kind.value} · "
                f"{trust} · tags: {tags}"
            )
    else:
        lines.append("- **Context pack:** none")
    if session.never_redact:
        lines.append(f"- **Never redact:** {', '.join(session.never_redact)}")
    rule_count = len(session.never_send.blocked_patterns or []) if session.never_send else 0
    lines.append(f"- **Never Send rules:** {rule_count} (phrases withheld from this record)")
    for rnd in session.rounds:
        if not rnd.egress_audit:
            continue
        seats = sorted({a.get("seat") for a in rnd.egress_audit if a.get("seat") is not None})
        actions: dict[str, int] = {}
        for record in rnd.egress_audit:
            action = str(record.get("action") or "unknown")
            actions[action] = actions.get(action, 0) + 1
        detail = ", ".join(f"{action} ×{count}" for action, count in sorted(actions.items()))
        lines.append(
            f"- **Round {rnd.number} egress audit:** {len(rnd.egress_audit)} action(s) "
            f"for seat(s) {seats} — {detail}"
        )
    lines.append("")
    return lines


def _structured_minutes_lines(rnd: Round, session: Session) -> list[str]:
    minutes = rnd.minutes if rnd.minutes is not None else extract_deterministic_minutes(rnd, session)
    rendered = render_round_minutes(minutes, session, supervisor_view=True)
    return [f"  {_scrub_never_send(line, session)}" for line in rendered]


# --- Artifact builders (pure — no filesystem) ------------------------------


def build_attribution_map(session: Session) -> str:
    """number↔author map. Correct under excuse/promote: labels are seat-stable."""
    anon = "ON" if session.anonymity else "OFF"
    lines = [
        f"# Attribution Map — Session {session.id}",
        "",
        f"- **Anonymity:** {anon} "
        f"(panel sees the anonymous label only; this map is supervisor-facing)",
        f"- **Chair seat:** {session.chair_seat if session.chair_seat else '—'}",
        "",
        "The anonymous label is bound to the **seat**, which never changes across "
        "excuse/promote events — so this number↔author mapping stays stable while "
        "the Status/Chair columns reflect the current session state.",
        "",
        "| Seat | Anon label | Alias | Model | Status | Chair |",
        "|------|-----------|-------|-------|--------|-------|",
    ]
    for e in sorted(session.experts, key=lambda x: x.seat):
        status = "active" if e.active else "excused"
        chair = "yes" if e.is_chair else "—"
        lines.append(
            f"| {e.seat} | Expert {e.seat} | {e.alias} | {e.model} | {status} | {chair} |"
        )

    events = _events(session)
    lines.append("")
    lines.append("## Events")
    if events:
        lines.extend(f"- {ev}" for ev in events)
    else:
        lines.append("- (no excuse/promote events)")
    lines.append("")
    return "\n".join(lines)


def _round_curation_lines(rnd: Round, session: Session) -> list[str]:
    """Supervisor comment / excuse / chair lines for a round (if any)."""
    out: list[str] = []
    cur = rnd.curation
    if not cur:
        return out
    if cur.comment:
        out.append(f"**Supervisor comment:** {_scrub_never_send(cur.comment, session)}")
    if cur.excuse_seats:
        aliases = ", ".join(
            f"seat {s} ({(session.get_expert_by_seat(s).alias if session.get_expert_by_seat(s) else s)})"
            for s in cur.excuse_seats
        )
        out.append(f"**Excused:** {aliases}")
    if cur.promote_chair_seat is not None:
        s = cur.promote_chair_seat
        expert = session.get_expert_by_seat(s)
        alias = expert.alias if expert else f"seat-{s}"
        out.append(f"**Chair promoted:** seat {s} ({alias})")
    return out


def build_transcript(session: Session, pack: Optional[ContextPack] = None) -> str:
    """Full verbatim, attributed session log (supervisor record)."""
    experts = ", ".join(f"{e.alias} (seat {e.seat})" for e in session.experts)
    lines = [
        f"# Conference Transcript — Session {session.id}",
        "",
        f"- **Created:** {session.created_at}",
        f"- **Status:** {session.status.value}",
        f"- **Anonymity:** {'ON' if session.anonymity else 'OFF'}",
        f"- **Packet format:** {session.packet_format.value}",
        f"- **Context mode:** {session.context_mode.value}",
        f"- **Rounds:** {session.current_round_number} / cap {session.max_rounds}",
        f"- **Panel:** {experts}",
        "",
    ]
    if session.template_id:
        lines.insert(-1, f"- **Template:** `{session.template_id}`")
    lines.extend(_context_egress_lines(session, pack))
    lines.extend([
        "## Opening prompt",
        "",
        _scrub_never_send(session.prompt, session),
        "",
    ])
    if session.opening_preamble or session.procedure_rules:
        lines.extend(["## Procedure", ""])
        if session.opening_preamble:
            lines.extend([
                "### Opening preamble",
                "",
                _scrub_never_send(session.opening_preamble, session),
                "",
            ])
        if session.procedure_rules:
            lines.extend([
                "### Procedure rules",
                "",
                _scrub_never_send(session.procedure_rules, session),
                "",
            ])
    for rnd in session.rounds:
        lines.append(f"## Round {rnd.number}")
        lines.append("")
        if not rnd.takes:
            lines.append("_(no takes recorded)_")
            lines.append("")
        for take in rnd.takes:
            expert = session.get_expert_by_seat(take.seat)
            lines.append(
                f"### {_transcript_heading(session, take, expert)} — {_take_status_label(take.status)}"
            )
            lines.append("")
            lines.append(_scrub_never_send(take.content, session))
            if take.identity_redacted:
                lines.append("")
                lines.append("identity redacted")
            if take.supervisor_only:
                lines.append("")
                lines.append(
                    f"_(not sent to the panel)_ {_scrub_never_send(take.supervisor_only, session)}"
                )
            lines.append("")
        cur_lines = _round_curation_lines(rnd, session)
        if cur_lines:
            lines.extend(cur_lines)
            lines.append("")
    return "\n".join(lines)


def build_minutes(session: Session, pack: Optional[ContextPack] = None) -> str:
    """Rolling minutes with D4 compression.

    Older rounds are summarized to one line (kept/excluded counts + directives)
    plus structured Rolling Minutes (claims/dissent/open questions/decisions);
    the last `verbatim_rounds` rounds are excerpted with attributed kept takes.
    """
    verbatim_n = max(0, session.verbatim_rounds)
    total = len(session.rounds)
    # BL-017: same window the packet builder uses — one definition of "last N".
    older, recent = session.context_window()

    lines = [
        f"# Rolling Minutes — Session {session.id}",
        "",
        f"- **Status:** {session.status.value} · **Rounds:** {total} · "
        f"**Verbatim window:** last {verbatim_n}",
        "",
        f"**Prompt:** {_scrub_never_send(session.prompt, session)}",
        "",
    ]

    if older:
        lines.append("## Earlier rounds (summarized)")
        lines.append("")
        for rnd in older:
            kept = len(rnd.kept_takes)
            # BL-023: a FAILED take is a provider error, not a supervisor
            # judgement. Counting it as "excluded" puts a false claim in the
            # durable record — the minutes are the product, so this matters.
            failed = len(rnd.failed_takes)
            excluded = len(rnd.takes) - kept - failed
            summary = f"- **Round {rnd.number}:** {kept} kept, {excluded} excluded."
            if failed:
                summary += f" {failed} failed (provider error/timeout)."
            cur = rnd.curation
            if cur and cur.comment:
                summary += f" Directive: {_scrub_never_send(cur.comment, session)}"
            lines.append(summary)
            for extra in _round_curation_lines(rnd, session):
                # excuse / chair lines only (comment already inline above)
                if not extra.startswith("**Supervisor comment:**"):
                    lines.append(f"  - {extra}")
            lines.extend(_structured_minutes_lines(rnd, session))
        lines.append("")

    if recent:
        lines.append("## Recent rounds (verbatim window)")
        lines.append("")
        for rnd in recent:
            lines.append(f"### Round {rnd.number}")
            lines.append("")
            for take in rnd.kept_takes:
                expert = session.get_expert_by_seat(take.seat)
                excerpt = _excerpt(_scrub_never_send(take.content, session), 400)
                lines.append(f"- **{_transcript_heading(session, take, expert)}:** {excerpt}")
            cur_lines = _round_curation_lines(rnd, session)
            if cur_lines:
                lines.append("")
                lines.extend(cur_lines)
            lines.append("")
    notes = _anonymity_notes(session)
    if notes:
        lines.append("## Anonymity")
        lines.append("")
        for note in notes:
            lines.append(f"- {note}")
        lines.append("")
    lines.extend(_context_egress_lines(session, pack))
    return "\n".join(lines)


def build_decisions(session: Session, pack: Optional[ContextPack] = None) -> str:
    """Decisions & directives log — the substantive supervisor actions."""
    lines = [
        f"# Decisions & Directives — Session {session.id}",
        "",
        f"- Session opened with {len(session.experts)} experts; "
        f"anonymity {'ON' if session.anonymity else 'OFF'}.",
        f"- Context mode: {session.context_mode.value}; "
        f"write policy: {session.write_policy.value}; "
        f"context pack: {pack.id if pack else 'none'}.",
    ]
    if session.chair_seat:
        expert = session.get_expert_by_seat(session.chair_seat)
        alias = expert.alias if expert else f"seat-{session.chair_seat}"
        lines.append(f"- Chair (current): seat {session.chair_seat} ({alias}).")

    for rnd in session.rounds:
        cur = rnd.curation
        if not cur:
            continue
        if cur.comment:
            lines.append(f"- Round {rnd.number} directive: {_scrub_never_send(cur.comment, session)}")
    for ev in _events(session):
        lines.append(f"- {ev}")

    cs = session.chair_synthesis
    if cs is not None and cs.is_done:
        alias = _scrub_never_send(cs.chair_alias, session)
        lines.append(
            f"- Chair synthesis: completed by seat {cs.chair_seat} "
            f"({alias}) at {cs.completed_at}."
        )
    lines.append(f"- Final status: **{session.status.value}** after "
                 f"{session.current_round_number} round(s).")
    lines.append("")
    return "\n".join(lines)


def build_chair_synthesis(session: Session, pack: Optional[ContextPack] = None) -> str:
    """Exportable chair handoff (BL-018). Scrubbed, metadata-only egress notes.

    The synthesis is supervisor-facing, but this file is git-tracked like the
    rest of the set, so blocked patterns are redacted from the body and the
    egress section reports counts and reasons only — never a matched secret.
    """
    cs = session.chair_synthesis
    lines = [
        f"# Chair Synthesis — Session {session.id}",
        "",
        f"- **Created:** {cs.created_at if cs is not None else session.created_at}",
        f"- **Completed:** {cs.completed_at if cs is not None else '—'}",
    ]
    if cs is not None:
        alias = _scrub_never_send(cs.chair_alias, session)
        model = _scrub_never_send(cs.chair_model, session)
        lines.append(
            f"- **Chair:** seat {cs.chair_seat} · {alias} · {model} "
            f"({cs.chair_kind})"
        )
    if session.template_id:
        lines.append(f"- **Template:** `{session.template_id}`")
    if session.output_artifact_template:
        lines.append("- **Output artifact template:** applied (headings followed)")
    lines.append(
        f"- **Context mode:** "
        f"{_MODE_LABELS.get(session.context_mode.value, session.context_mode.value)}"
    )
    if pack is not None:
        lines.append(
            f"- **Context pack:** `{pack.id}` (sha256 `{pack.sha256[:12]}`) — "
            f"{len(pack.items)} item(s)"
        )
    else:
        lines.append("- **Context pack:** none")
    lines.append(f"- **Rounds:** {session.current_round_number}")
    lines.extend(["", "## Synthesis", ""])
    lines.append(_scrub_never_send(cs.content, session) if cs is not None else "")
    lines.append("")
    if cs is not None and cs.egress_audit:
        actions: dict[str, int] = {}
        for record in cs.egress_audit:
            action = str(record.get("action") or "unknown")
            actions[action] = actions.get(action, 0) + 1
        detail = ", ".join(f"{action} ×{count}" for action, count in sorted(actions.items()))
        lines.extend([
            "## Chair Egress Audit",
            "",
            f"- **Chair seat:** {cs.chair_seat} · tier "
            f"{cs.egress_audit[0].get('tier', '—')}",
            f"- {len(cs.egress_audit)} action(s) — {detail}",
            "- Metadata only: matched values are never written to this record.",
            "",
        ])
    return "\n".join(lines)


def _transcript_heading(session: Session, take, expert) -> str:
    """Anonymity off uses the session's neutral label. On keeps the audit heading."""
    if not session.anonymity:
        return session.answer_label(take.seat)
    alias = expert.alias if expert else f"seat-{take.seat}"
    return f"{alias} (seat {take.seat})"


def _excerpt(text: str, limit: int) -> str:
    """Single-line excerpt for minutes."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[:limit].rstrip() + " …"


# --- Stenographer (writes the set) -----------------------------------------


def cleanup_stale_staging(artifacts_dir: str | Path) -> int:
    """Remove orphaned `.staging-*` directories left behind by a hard crash (SC-05)."""
    base = Path(artifacts_dir)
    if not base.is_dir():
        return 0
    removed = 0
    for entry in base.iterdir():
        if entry.name.startswith(".staging-") and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


class Stenographer:
    """Writes the session artifact set to the working tree. Never runs git."""

    def __init__(self, artifacts_dir: str = "logs/minutes", machine: Optional[str] = None):
        self.artifacts_dir = Path(artifacts_dir)
        self.machine = machine or _machine_alias()

    def write(self, session: Session, pack: Optional[ContextPack] = None) -> dict[str, Path]:
        """Write the artifact set transactionally (BL-026). Returns name→path.

        Every document is rendered in memory, staged on the same filesystem,
        fsynced, and only then committed with ``os.replace``. Pre-existing
        targets (including a stale ``-synthesis.md`` when a re-run failed or
        was cancelled) are backed up first, so a failure part-way through the
        commit restores the whole old set instead of leaving new files beside
        stale ones. A brand-new set that fails leaves nothing behind.
        """
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        stem = artifact_stem(session, self.machine)

        artifacts = {
            "transcript": (f"{stem}.md", build_transcript(session, pack=pack)),
            "minutes": (f"{stem}-minutes.md", build_minutes(session, pack=pack)),
            "decisions": (f"{stem}-decisions.md", build_decisions(session, pack=pack)),
            "attribution": (f"{stem}-attribution.md", build_attribution_map(session)),
        }
        cs = session.chair_synthesis
        if cs is not None and cs.is_done:
            artifacts["synthesis"] = (
                f"{stem}-synthesis.md", build_chair_synthesis(session, pack=pack),
            )

        for filename, _content in artifacts.values():
            if Path(filename).name != filename:
                raise ValueError(f"Artifact filename must be a basename: {filename!r}")
        synthesis_filename = f"{stem}-synthesis.md"
        if Path(synthesis_filename).name != synthesis_filename:
            raise ValueError(f"Artifact filename must be a basename: {synthesis_filename!r}")
        stale_synthesis = (
            self.artifacts_dir / synthesis_filename
            if "synthesis" not in artifacts else None
        )

        stage_dir = self.artifacts_dir / f".staging-{stem}-{uuid.uuid4().hex[:8]}"
        backup_dir = stage_dir / ".backup"
        stage_dir.mkdir()
        backup_dir.mkdir()
        replaced_existing: list[tuple[Path, Path]] = []
        created_new: list[Path] = []
        staged: dict[str, tuple[Path, Path]] = {}
        try:
            for name, (filename, content) in artifacts.items():
                staged_path = stage_dir / filename
                with open(staged_path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                staged[name] = (self.artifacts_dir / filename, staged_path)
            for target, _staged_path in staged.values():
                if target.exists():
                    shutil.copy2(target, backup_dir / target.name)
            stale_existed = bool(stale_synthesis is not None and stale_synthesis.exists())
            if stale_existed and stale_synthesis is not None:
                shutil.copy2(stale_synthesis, backup_dir / stale_synthesis.name)
            for target, staged_path in staged.values():
                existed = target.exists()
                os.replace(staged_path, target)
                if existed:
                    replaced_existing.append((target, backup_dir / target.name))
                else:
                    created_new.append(target)
            if stale_existed and stale_synthesis is not None:
                stale_synthesis.unlink(missing_ok=True)
                replaced_existing.append(
                    (stale_synthesis, backup_dir / stale_synthesis.name)
                )
        except BaseException as exc:
            rollback_errors: list[str] = []
            try:
                for target, backup_path in replaced_existing:
                    try:
                        os.replace(backup_path, target)
                    except OSError as rb_exc:
                        rollback_errors.append(f"restore {target.name}: {rb_exc}")
                for target in created_new:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError as rb_exc:
                        rollback_errors.append(f"remove {target.name}: {rb_exc}")
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)
            if rollback_errors and hasattr(exc, "add_note"):
                exc.add_note("Rollback issues: " + "; ".join(rollback_errors))
            raise
        shutil.rmtree(stage_dir, ignore_errors=True)
        return {name: target for name, (target, _staged) in staged.items()}
