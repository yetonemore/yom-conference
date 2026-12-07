"""Round manager — orchestrates the conference loop per D18/SPEC.

Flow: setup → round N (parallel takes) → curation gate → broadcast → repeat.
Enforces round cap (D4) and panel cap (C6). CLI-driveable for Phase 1;
FastAPI-driven from Phase 2.
"""

from __future__ import annotations

import copy
import time
from typing import Optional

from conference_engine.config import EngineConfig
from conference_engine.context_pack import extract_deterministic_minutes
from conference_engine.curation import apply_curation
from conference_engine.expert_caller import call_experts
from conference_engine.models import (
    ChairSynthesis,
    ContextMode,
    ContextPack,
    CurationAction,
    Expert,
    NeverSendPolicy,
    Round,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
    WritePolicy,
    _utcnow,
)
from conference_engine.participants import quarantine_raw_event_stream
from conference_engine.round_runner import round_in_progress
from conference_engine.packet_builder import (
    build_chair_packet,
    build_packet_for_seat,
    build_safe_packet_record,
    exposure_tags_for_seat,
)
from conference_engine.resource_log import ResourceLogger
from conference_engine.session_store import SessionLocks, SessionStore
from conference_engine.stenographer import Stenographer


class RoundManager:
    """Orchestrates conference session rounds."""

    def __init__(
        self,
        config: EngineConfig,
        store: Optional[SessionStore] = None,
        stenographer: Optional[Stenographer] = None,
        resource_logger: Optional[ResourceLogger] = None,
        locks: Optional[SessionLocks] = None,
    ):
        self.config = config
        self.store = store
        self.stenographer = stenographer
        self.resource_logger = resource_logger
        self.locks = locks

    def write_artifacts(self, session: Session) -> dict:
        """Write the durable markdown record via the stenographer (Phase 3).

        No-op (returns {}) when no stenographer is wired. Never runs git —
        committing the artifact set remains a human action in v1.
        """
        if not self.stenographer:
            return {}
        pack = None
        if self.store and session.context_pack_id:
            pack = self.store.load_pack(session.context_pack_id)
        return self.stenographer.write(session, pack=pack)

    def create_session(
        self,
        prompt: str,
        experts: Optional[list[Expert]] = None,
        anonymity: Optional[bool] = None,
        chair_seat: Optional[int] = None,
        label_format: Optional[str] = None,
        context_mode: Optional[ContextMode] = None,
        write_policy: Optional[WritePolicy] = None,
        context_pack_id: Optional[str] = None,
        never_send: Optional[NeverSendPolicy] = None,
        never_redact: Optional[list[str]] = None,
        max_rounds: Optional[int] = None,
        verbatim_rounds: Optional[int] = None,
        packet_format=None,
        template_id: Optional[str] = None,
        opening_preamble: str = "",
        procedure_rules: str = "",
        secretary_default: str = "",
        output_artifact_template: str = "",
    ) -> Session:
        """Create a new session from config defaults + overrides.

        C6: enforces panel cap (max_experts) at creation time.
        Carry-forward: deep-copies the panel to prevent cross-session state
        bleed — including an explicitly passed ``experts`` list. The web route
        filters ``config.panel`` and hands over the same objects; without the
        copy, an excuse or chair promotion would rewrite the process-wide
        config panel and poison every later session (QDR review 2026-07-25).
        """
        panel = copy.deepcopy(experts if experts is not None else self.config.panel)

        # C6 — panel cap enforcement
        if len(panel) > self.config.max_experts:
            raise PanelCapExceeded(
                f"Panel has {len(panel)} experts; max is {self.config.max_experts}. "
                f"Reduce the panel before creating a session."
            )

        if context_mode is None:
            mode = ContextMode.BLIND
        elif isinstance(context_mode, ContextMode):
            mode = context_mode
        else:
            mode = ContextMode(str(context_mode))
        if write_policy is None:
            # Owner-locked default for Mode 2 writes: one designated writer.
            policy = (
                WritePolicy.DESIGNATED_WRITER
                if mode == ContextMode.LIVE_WRITE else WritePolicy.NONE
            )
        elif isinstance(write_policy, WritePolicy):
            policy = write_policy
        else:
            policy = WritePolicy(str(write_policy))

        session = Session(
            prompt=prompt,
            anonymity=anonymity if anonymity is not None else self.config.anonymity_default,
            packet_format=(
                packet_format if packet_format is not None else self.config.packet_format
            ),
            max_rounds=max_rounds if max_rounds is not None else self.config.max_rounds,
            verbatim_rounds=(
                verbatim_rounds if verbatim_rounds is not None else self.config.verbatim_rounds
            ),
            experts=panel,
            chair_seat=chair_seat or self.config.chair_seat,
            label_format=label_format or self.config.label_format,
            context_mode=mode,
            write_policy=policy,
            context_pack_id=context_pack_id,
            never_send=never_send if never_send is not None else NeverSendPolicy(),
            never_redact=list(never_redact or []),
            template_id=template_id,
            opening_preamble=opening_preamble or "",
            procedure_rules=procedure_rules or "",
            secretary_default=secretary_default or "",
            output_artifact_template=output_artifact_template or "",
        )
        if session.chair_seat:
            # QDR review 2026-07-25: the new-session form lets a chair seat be
            # picked while that seat is unchecked from the panel — refuse the
            # ghost seat instead of recording a chair no expert holds.
            if session.get_expert_by_seat(session.chair_seat) is None:
                raise UnknownSeat(
                    f"Chair seat {session.chair_seat} is not on the panel. "
                    f"Include the seat in the panel or pick another chair."
                )
            for e in session.experts:
                e.is_chair = (e.seat == session.chair_seat)
        session.status = SessionStatus.ACTIVE
        if self.store:
            self.store.save(session)
        return session

    def _guard_round_start(self, session: Session) -> None:
        """Shared gate for an inline round and a background arm."""
        if session.status != SessionStatus.ACTIVE:
            raise SessionNotActive(
                f"Session is {session.status.value}; rounds only run on an active "
                f"session."
            )

        if session.at_round_cap:
            raise RoundCapReached(
                f"Round cap ({session.max_rounds}) reached. Wrap the session."
            )

        if session.rounds and session.rounds[-1].curation is None:
            raise CurationRequired(
                f"Curate round {session.rounds[-1].number} before starting round "
                f"{session.rounds[-1].number + 1}."
            )

    def arm_round(self, session: Session) -> Round:
        """Record a round whose seats are still queued, then return.

        The caller starts the supervisor after this save. The next round stays
        refused until curation, because this round has no curation yet.
        """
        self._guard_round_start(session)
        round_number = session.current_round_number + 1
        pack = (
            self.store.load_pack(session.context_pack_id)
            if self.store and session.context_pack_id else None
        )
        packet = build_safe_packet_record(session, round_number, pack=pack)
        takes = [
            Take(
                seat=expert.seat,
                round_number=round_number,
                content="",
                status=TakeStatus.PENDING,
                # Slice B §4: a relay seat waits for the supervisor's paste,
                # not for a provider task. Nothing dispatches it.
                run_state=(
                    "awaiting_relay" if expert.kind == "relay" else "queued"
                ),
            )
            for expert in session.active_experts
        ]
        rnd = Round(number=round_number, takes=takes, packet_sent=packet)
        session.rounds.append(rnd)
        if self.store:
            self.store.save(session)
        return rnd

    async def run_round(self, session: Session) -> Round:
        """Execute one round: build packet → call experts → collect takes.

        BL-016/H1: lifecycle invariants live here, not in the templates, so the
        CLI, the web routes and any future API share one gate.
        """
        self._guard_round_start(session)
        round_number = session.current_round_number + 1
        pack = (
            self.store.load_pack(session.context_pack_id)
            if self.store and session.context_pack_id else None
        )
        if self.store and session.context_pack_id and pack is None:
            takes = [
                Take(
                    seat=expert.seat,
                    round_number=round_number,
                    content=(
                        f"[ERROR] Expert {expert.seat}: "
                        "context pack missing — refused to dispatch"
                    ),
                    status=TakeStatus.FAILED,
                    run_state="failed",
                )
                for expert in session.active_experts
            ]
            rnd = Round(
                number=round_number, takes=takes, packet_sent="", egress_audit=[],
            )
            session.rounds.append(rnd)
            self.store.save(session)
            return rnd
        packet_record = build_safe_packet_record(session, round_number, pack=pack)

        wall0 = time.perf_counter()
        cpu0 = time.process_time()
        # BL-019: a non-positive timeout means "no bound" (documented escape
        # hatch for long local models).
        timeout_s = self.config.expert_timeout_s
        # Always build per-seat packets: taint omission (A-04) and dynamic
        # anonymity redaction (A-11) apply even with no pack or patterns.
        packet_by_seat: dict[int, str] = {}
        egress_audit: list[dict] = []
        exposure: dict[int, list[str]] = {}
        for expert in session.active_experts:
            seat_packet, audit = build_packet_for_seat(
                session, round_number, expert, pack=pack,
            )
            packet_by_seat[expert.seat] = seat_packet
            egress_audit.extend(audit)
            exposure[expert.seat] = exposure_tags_for_seat(
                session, round_number, expert, pack,
            )
        takes = await call_experts(
            experts=[e for e in session.active_experts if e.kind != "relay"],
            packet=packet_record,
            round_number=round_number,
            provider_mode=self.config.provider_mode,
            timeout_s=timeout_s if timeout_s and timeout_s > 0 else None,
            anonymity=session.anonymity,
            identity_packs=list(self.config.identity_packs or []),
            never_redact=list(session.never_redact or []),
            packet_by_seat=packet_by_seat,
            all_experts=list(session.experts),
        )
        # Relay seats land as PENDING/awaiting_relay — zero external dispatch.
        takes.extend(
            Take(
                seat=expert.seat,
                round_number=round_number,
                content="",
                status=TakeStatus.PENDING,
                run_state="awaiting_relay",
            )
            for expert in session.active_experts if expert.kind == "relay"
        )
        takes.sort(key=lambda t: t.seat)
        for take in takes:
            if take.seat in exposure and not take.declassified:
                take.restricted_tags_seen = list(exposure[take.seat])
        wall_s = time.perf_counter() - wall0
        cpu_s = time.process_time() - cpu0

        rnd = Round(number=round_number, takes=takes, packet_sent=packet_record,
                    egress_audit=egress_audit)
        session.rounds.append(rnd)

        if self.resource_logger:
            # Telemetry for OI-4; never breaks the loop (logger swallows I/O errors).
            self.resource_logger.record(
                session_id=session.id,
                round_number=round_number,
                experts=len(session.active_experts),
                wall_s=wall_s,
                cpu_s=cpu_s,
            )

        if self.store:
            self.store.save(session)
        return rnd

    def curate(
        self,
        session: Session,
        action: CurationAction,
        allow_recurate: bool = False,
    ) -> Round:
        """Apply curation to the latest round.

        BL-016/H1: refuses on a non-active session, with no round to curate, or
        on an already-curated round unless the caller passes an explicit
        ``allow_recurate`` (supervisor edit). Silent overwrite is the M10 bug.
        """
        if session.status != SessionStatus.ACTIVE:
            raise SessionNotActive(
                f"Session is {session.status.value}; curation only applies to an "
                f"active session."
            )

        if not session.rounds:
            raise NoRoundToCurate("No rounds to curate. Run a round first.")

        latest = session.rounds[-1]
        if round_in_progress(session):
            raise RoundStillRunning(
                f"Round {latest.number} is still running. Wait or cancel before "
                f"curating."
            )
        if latest.curation is not None and not allow_recurate:
            raise AlreadyCurated(
                f"Round {latest.number} is already curated. Pass allow_recurate "
                f"to edit an applied curation."
            )

        # QDR review 2026-07-25: a curation naming a seat nobody holds must be
        # refused whole, before anything is applied — not half-applied with the
        # excuse silently ignored and a ghost chair written into the record.
        known = {e.seat for e in session.experts}
        referenced = set(action.exclude_seats) | set(action.excuse_seats)
        if action.promote_chair_seat is not None:
            referenced.add(action.promote_chair_seat)
        unknown = sorted(referenced - known)
        if unknown:
            raise UnknownSeat(
                f"Curation references seat(s) {unknown} not on this session's "
                f"panel (seats: {sorted(known)})."
            )

        curated = apply_curation(session, action)
        curated.minutes = extract_deterministic_minutes(curated, session)
        if self.store:
            self.store.save(session)
        return curated

    def _cancel_pending_relays(self, session: Session) -> None:
        """Resolve any awaiting_relay takes before closing a session (SB-04)."""
        for rnd in session.rounds:
            for take in rnd.takes:
                if take.run_state == "awaiting_relay":
                    take.status = TakeStatus.FAILED
                    take.content = f"[ERROR] Expert {take.seat}: cancelled"
                    take.run_state = "cancelled"
                    take.stop_reason = "cancelled"

    @staticmethod
    def _has_running_provider_seats(session: Session) -> bool:
        """True if the latest uncurated round has non-relay seats in flight (SC-03)."""
        if not session.rounds:
            return False
        last = session.rounds[-1]
        if last.curation is not None:
            return False
        return any(take.run_state in ("queued", "running") for take in last.takes)

    def wrap_session(self, session: Session) -> Session:
        """Mark session as wrapped (converged); write the durable record.

        A finished session is final (review S1). Allowed: ACTIVE or
        SUMMARIZING → WRAPPED. Anything else, including a second wrap, is
        refused before the status or the minutes change.
        """
        if session.status not in (SessionStatus.ACTIVE, SessionStatus.SUMMARIZING):
            raise SessionNotActive(
                f"Session is {session.status.value}; a finished session is final "
                f"and cannot be wrapped again. The minutes were not overwritten."
            )
        if self._has_running_provider_seats(session):
            raise RoundStillRunning(
                "A round still has seats running — wait or cancel the round before wrapping."
            )
        cs = session.chair_synthesis
        if cs is not None and cs.status in ("queued", "running"):
            raise ChairSynthesisRunning(
                "Chair synthesis is still running — wait or cancel it before wrapping."
            )
        self._cancel_pending_relays(session)
        if cs is not None and cs.status == "awaiting_relay":
            cs.status = "cancelled"
            cs.stop_reason = "cancelled"
            cs.error = "Cancelled when session wrapped."
        session.status = SessionStatus.WRAPPED
        if self.store:
            self.store.save(session)
        self.write_artifacts(session)
        # S6: a wrapped session is finished, so its lock must not live on.
        if self.locks is not None:
            self.locks.evict(session.id)
        return session

    def request_summary(self, session: Session) -> Session:
        """Close the rounds and write the record. Does NOT call a chair model.

        BL-018/B (decided 2026-07-25): the name is historical. This is a state
        transition plus an artifact write — it never calls a chair. Slice C
        added the explicit chair run on the SUMMARIZING screen; the supervisor
        still has to ask for it, and may write the handoff themselves instead.
        UI copy must not imply a summary is on its way.

        Allowed only from ACTIVE. A wrapped session cannot go back to
        summarising, and a second summary request must not rewrite the minutes.
        """
        if session.status != SessionStatus.ACTIVE:
            raise SessionNotActive(
                f"Session is {session.status.value}; only an active session can "
                f"be marked for summary. A finished session cannot go back to "
                f"summarising, and the minutes were not overwritten."
            )
        if self._has_running_provider_seats(session):
            raise RoundStillRunning(
                "A round still has seats running — wait or cancel the round before marking for summary."
            )
        self._cancel_pending_relays(session)
        session.status = SessionStatus.SUMMARIZING
        if self.store:
            self.store.save(session)
        self.write_artifacts(session)
        return session

    def arm_chair_synthesis(
        self,
        session: Session,
        *,
        chair_seat: Optional[int] = None,
        instructions: str = "",
        pack: Optional[ContextPack] = None,
    ) -> tuple[ChairSynthesis, Expert, str]:
        """Arm one explicit chair synthesis run (BL-018). Never automatic.

        Only a session marked for summary may run one; WRAPPED is final. The
        packet is built here and handed to the caller — it is never stored in
        SQLite, so a relay chair's copy/download always rebuilds it against
        the current anonymity and egress settings.
        """
        if session.status != SessionStatus.SUMMARIZING:
            raise SessionNotActive(
                f"Session is {session.status.value}; chair synthesis only runs on "
                f"a session marked for summary. A finished session is final."
            )
        existing = session.chair_synthesis
        if existing is not None and existing.status in ("queued", "running"):
            raise ChairSynthesisRunning(
                "Chair synthesis is already running — wait or cancel it first."
            )
        seat = chair_seat if chair_seat is not None else session.chair_seat
        if seat is None:
            raise UnknownSeat(
                "No chair seat is set. Pick an active seat to run chair synthesis."
            )
        chair = session.get_expert_by_seat(int(seat))
        if chair is None or not chair.active:
            raise UnknownSeat(
                f"Chair seat {seat} is not an active seat on this panel."
            )
        # Validate fail-closed pack presence BEFORE mutating session.chair_seat (SC-06).
        if session.context_pack_id and pack is None:
            raise LifecycleError(
                "Context pack missing — refused to build chair synthesis packet."
            )
        packet, audit = build_chair_packet(
            session, chair, pack=pack, instructions=instructions,
        )
        session.chair_seat = chair.seat
        for expert in session.experts:
            expert.is_chair = (expert.seat == chair.seat)
        session.chair_synthesis = ChairSynthesis(
            chair_seat=chair.seat,
            chair_alias=chair.display_name,
            chair_model=chair.model,
            chair_kind=chair.kind or "model",
            status="awaiting_relay" if (chair.kind or "model") == "relay" else "queued",
            instructions=instructions.strip()[:4000],
            egress_audit=audit,
        )
        if self.store:
            self.store.save(session)
        return session.chair_synthesis, chair, packet

    def run_chair_synthesis_inline(
        self, session: Session, chair: Expert, packet: str
    ) -> ChairSynthesis:
        """Mock-mode chair synthesis: deterministic, offline, no provider call.

        The content stays supervisor-facing. The stenographer scrubs it with
        the Never Send policy before anything reaches disk or an export.
        """
        cs = session.chair_synthesis
        if cs is None:
            raise LifecycleError("No chair synthesis is armed for this session.")
        content = _mock_chair_content(session, chair, packet)
        probe = quarantine_raw_event_stream(Take(
            seat=chair.seat,
            round_number=session.current_round_number,
            content=content,
            status=TakeStatus.KEPT,
        ))
        if probe.status == TakeStatus.KEPT:
            cs.content = content
            cs.status = "done"
            cs.error = ""
        else:
            cs.content = probe.content
            cs.supervisor_only = probe.supervisor_only
            cs.status = "failed"
            cs.error = probe.content
        cs.completed_at = _utcnow()
        if self.store:
            self.store.save(session)
        self.write_artifacts(session)
        return cs


def _mock_chair_content(session: Session, chair: Expert, packet: str) -> str:
    """Deterministic mock synthesis. Headings follow the session template."""
    headings = [
        line.strip()
        for line in (session.output_artifact_template or "").splitlines()
        if line.strip().startswith("#")
    ]
    if not headings:
        headings = [
            "## Decision / Recommendation",
            "## Consensus & Strongest Arguments",
            "## Unresolved Dissent & Risks",
            "## Open Questions",
            "## Concrete Next Steps",
        ]
    kept = sum(len(r.kept_takes) for r in session.rounds)
    preview = " ".join((session.prompt or "").split())[:80]
    bodies = [
        f"[Mock chair synthesis — seat {chair.seat}] Session {session.id} asked: "
        f"\"{preview}\". This is a simulated synthesis for testing the chair loop.",
        f"{session.current_round_number} round(s) recorded, {kept} kept response(s) "
        f"across {len(session.active_experts)} active seat(s).",
        "No dissent was resolved by this mock pass; the supervisor must judge the "
        "kept responses themselves.",
        "Which trade-off does the panel still disagree on?",
        "Re-run chair synthesis with a real provider seat, or write the handoff "
        "from the minutes.",
    ]
    if session.output_artifact_template:
        bodies[0] += " The session's output artifact template supplied the headings."
    parts: list[str] = []
    for index, heading in enumerate(headings):
        parts.extend([heading, "", bodies[index % len(bodies)], ""])
    return "\n".join(parts).strip() + "\n"


class RoundCapReached(Exception):
    """Raised when the session hits its round cap."""
    pass


class PanelCapExceeded(Exception):
    """Raised when the panel exceeds max_experts (C6)."""
    pass


class LifecycleError(Exception):
    """Base for session lifecycle violations (BL-016/H1).

    Callers that only need "the engine refused" can catch this; the web layer
    catches it to answer 409 instead of 500.
    """
    pass


class SessionNotActive(LifecycleError):
    """Raised when an operation needs an ACTIVE session and the session is not."""
    pass


class CurationRequired(LifecycleError):
    """Raised when a new round starts before the previous one was curated."""
    pass


class RoundStillRunning(LifecycleError):
    """Raised when curation is asked for while a seat has not landed."""
    pass


class ChairSynthesisRunning(LifecycleError):
    """Raised when a chair synthesis is in flight and the action must wait."""
    pass


class AlreadyCurated(LifecycleError):
    """Raised when curation would silently overwrite an applied curation (M10)."""
    pass


class NoRoundToCurate(LifecycleError):
    """Raised when curation is requested with no round on the session."""
    pass


class UnknownSeat(LifecycleError):
    """Raised when a chair/curation action references a seat nobody holds.

    QDR review 2026-07-25: half-applying such an action leaves the audit
    record claiming a chair or an excuse that never existed on the panel.
    """
    pass
