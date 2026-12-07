"""Background rounds. No durable job queue.

The page returns as soon as the round is armed. Each seat is saved under the
session lock when it lands. On startup, a seat still marked queued or running
is FAILED and its dispatch is stopped. Inline mock rounds do not come here.
"""

from __future__ import annotations

import asyncio
import time

from conference_engine.expert_caller import call_experts
from conference_engine.gateway import (
    cancel_event_var,
    friendly_error_message,
    gateway_client_var,
    progress_var,
)
from conference_engine.models import Session, SessionStatus, Take, TakeStatus, _utcnow
from conference_engine.packet_builder import build_packet_for_seat, exposure_tags_for_seat
from conference_engine.participants import (
    participant_for,
    quarantine_raw_event_stream,
    resolve_timeout,
)


def round_in_progress(session: Session) -> bool:
    """True while the latest round still has a seat that has not landed."""
    if session.status != SessionStatus.ACTIVE or not session.rounds:
        return False
    last = session.rounds[-1]
    if last.curation is not None:
        return False
    return any(
        take.status == TakeStatus.PENDING
        or take.run_state in ("queued", "running", "awaiting_relay")
        for take in last.takes
    )


def provider_round_running(session: Session) -> bool:
    """True when at least one non-relay seat is still executing (queued/running).

    Live 2s polling is driven by this rather than ``round_in_progress`` so a
    relay-only round does not wipe the supervisor's paste textarea (SB-05).
    """
    if not round_in_progress(session):
        return False
    last = session.rounds[-1]
    return any(take.run_state in ("queued", "running") for take in last.takes)


def chair_synthesis_in_progress(session: Session) -> bool:
    """True while a chair synthesis is armed, executing, or waiting for a paste."""
    cs = session.chair_synthesis
    return (
        session.status == SessionStatus.SUMMARIZING
        and cs is not None
        and cs.status in ("queued", "running", "awaiting_relay")
    )


def chair_provider_running(session: Session) -> bool:
    """True only while a provider chair is executing — never for a relay wait.

    Live 2s polling is driven by this so a chair relay card does not wipe the
    supervisor's paste textarea (same contract as SB-05 for round relays).
    """
    cs = session.chair_synthesis
    return (
        session.status == SessionStatus.SUMMARIZING
        and cs is not None
        and cs.status in ("queued", "running")
    )


class RoundSupervisor:
    """One process-local runner. A restart drops it; startup recovery mops up."""

    def __init__(self, manager, store, locks, gateway=None):
        self.manager = manager
        self.store = store
        self.locks = locks
        self.gateway = gateway
        self._events: dict[tuple[str, int, int], asyncio.Event] = {}
        self._seat_tasks: dict[tuple[str, int, int], asyncio.Task] = {}
        self._rounds: dict[str, asyncio.Task] = {}
        # Cancels that arrive before the seat task has registered its event.
        self._pending: set[tuple[str, int, int]] = set()
        self._cancel_rounds: set[tuple[str, int]] = set()
        # Restricted-tag exposure per seat for the round in flight, stamped
        # onto each take as it lands.
        self._exposure: dict[tuple[str, int], dict[int, list[str]]] = {}
        # Chair synthesis runs (BL-018). One active run per session, guarded by
        # per-run token so a stale/cancelled task can never clobber a newer run
        # or pop a live run's task/event handles (SC-01).
        self._chair_tasks: dict[str, asyncio.Task] = {}
        self._chair_events: dict[str, asyncio.Event] = {}
        self._chair_run_ids: dict[str, str] = {}
        self._pending_chair: set[str] = set()
        self._cancelled_chair_runs: set[str] = set()

    def start(self, session_id: str, round_number: int) -> None:
        task = asyncio.get_running_loop().create_task(
            self._run(session_id, round_number)
        )
        self._rounds[session_id] = task

    def cancel_seat(self, session_id: str, round_number: int, seat: int) -> None:
        key = (session_id, round_number, seat)
        self._pending.add(key)
        event = self._events.get(key)
        if event is not None:
            event.set()
        task = self._seat_tasks.get(key)
        if task is not None and not task.done():
            task.cancel()

    def cancel_round(self, session_id: str, round_number: int) -> None:
        self._cancel_rounds.add((session_id, round_number))
        for sid, number, seat in list(self._events):
            if sid == session_id and number == round_number:
                self.cancel_seat(sid, number, seat)

    async def _run(self, session_id: str, round_number: int) -> None:
        seat_packets: dict[int, str] = {}
        async with self.locks.hold(session_id):
            session = self.store.load(session_id)
            if session is None or not session.rounds:
                return
            rnd = session.rounds[-1]
            if rnd.number != round_number:
                return
            anonymity = session.anonymity
            never_redact = list(session.never_redact or [])
            experts = [expert for expert in session.experts if expert.active]
            pack = (
                self.store.load_pack(session.context_pack_id)
                if session.context_pack_id else None
            )
            if session.context_pack_id and pack is None:
                # Fail closed: a referenced pack that cannot be loaded must
                # never degrade into an unfiltered dispatch.
                for take in rnd.takes:
                    take.status = TakeStatus.FAILED
                    take.run_state = "failed"
                    take.content = (
                        f"[ERROR] Expert {take.seat}: context pack missing — "
                        "refused to dispatch"
                    )
                self.store.save(session)
                return
            egress_audit: list[dict] = []
            exposure: dict[int, list[str]] = {}
            for expert in experts:
                seat_packet, audit = build_packet_for_seat(
                    session, round_number, expert, pack=pack,
                )
                seat_packets[expert.seat] = seat_packet
                egress_audit.extend(audit)
                exposure[expert.seat] = exposure_tags_for_seat(
                    session, round_number, expert, pack,
                )
            rnd.egress_audit = egress_audit
            self._exposure[(session_id, round_number)] = exposure
            started = _utcnow()
            for take in rnd.takes:
                if take.run_state == "queued":
                    take.run_state = "running"
                    take.started_at = started
            self.store.save(session)
        provider_mode = self.manager.config.provider_mode
        fallback = self.manager.config.expert_timeout_s
        timeout_s = fallback if fallback and fallback > 0 else None
        token = gateway_client_var.set(self.gateway)

        async def on_take(take: Take) -> None:
            await self._replace_take(session_id, round_number, take)

        async def on_progress(seat: int, line: str) -> None:
            async with self.locks.hold(session_id):
                current = self.store.load(session_id)
                if current is None or current.status != SessionStatus.ACTIVE or not current.rounds:
                    return
                latest = current.rounds[-1]
                if latest.number != round_number or latest.curation is not None:
                    return
                for take in latest.takes:
                    if take.seat == seat and take.run_state == "running":
                        take.progress = (line or "")[:240]
                        break
                self.store.save(current)

        async def one(expert) -> None:
            key = (session_id, round_number, expert.seat)
            if key in self._pending or (session_id, round_number) in self._cancel_rounds:
                self._pending.discard(key)
                await self._mark_cancelled(session_id, round_number, expert.seat)
                return
            event = asyncio.Event()
            self._events[key] = event
            if key in self._pending or (session_id, round_number) in self._cancel_rounds:
                event.set()
            cancel_token = cancel_event_var.set(event)
            progress_token = progress_var.set(
                lambda line, seat=expert.seat: on_progress(seat, line)
            )
            try:
                await call_experts(
                    [expert],
                    seat_packets[expert.seat],
                    round_number,
                    provider_mode,
                    timeout_s,
                    anonymity=anonymity,
                    on_take=on_take,
                    identity_packs=list(self.manager.config.identity_packs or []),
                    never_redact=never_redact,
                    all_experts=list(session.experts),
                )
            except asyncio.CancelledError:
                await self._mark_cancelled(session_id, round_number, expert.seat)
            finally:
                cancel_event_var.reset(cancel_token)
                progress_var.reset(progress_token)
                self._events.pop(key, None)
                self._seat_tasks.pop(key, None)

        try:
            tasks = []
            for expert in experts:
                # Slice B §4: relay seats are armed awaiting_relay by
                # arm_round and land only via the paste-back route. No
                # dispatch task is created for them, in any provider mode.
                if expert.kind == "relay":
                    continue
                task = asyncio.create_task(one(expert))
                self._seat_tasks[(session_id, round_number, expert.seat)] = task
                tasks.append(task)
            if tasks:
                await asyncio.gather(*tasks)
        finally:
            gateway_client_var.reset(token)
            self._rounds.pop(session_id, None)
            self._exposure.pop((session_id, round_number), None)

    def start_chair(
        self, session_id: str, chair_seat: int, packet: str, run_id: str = ""
    ) -> None:
        # A cancel from an earlier run must not kill this fresh one (SC-01).
        self._pending_chair.discard(session_id)
        if run_id:
            self._chair_run_ids[session_id] = run_id
        task = asyncio.get_running_loop().create_task(
            self._run_chair(session_id, chair_seat, packet, run_id=run_id)
        )
        self._chair_tasks[session_id] = task

    def cancel_chair(self, session_id: str, run_id: str = "") -> None:
        active_run = self._chair_run_ids.get(session_id, "")
        if run_id:
            self._cancelled_chair_runs.add(run_id)
            if active_run and active_run != run_id:
                return
        elif active_run:
            self._cancelled_chair_runs.add(active_run)
        else:
            self._pending_chair.add(session_id)
        event = self._chair_events.get(session_id)
        if event is not None:
            event.set()
        task = self._chair_tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()

    async def _run_chair(
        self, session_id: str, chair_seat: int, packet: str, run_id: str = ""
    ) -> None:
        current_task = asyncio.current_task()
        event: asyncio.Event | None = None
        cancel_token = None
        gateway_token = None
        progress_token = None
        active_run_id = run_id
        try:
            async with self.locks.hold(session_id):
                session = self.store.load(session_id)
                if session is None:
                    return
                cs = session.chair_synthesis
                if (
                    session.status != SessionStatus.SUMMARIZING
                    or cs is None
                    or cs.status not in ("queued", "running")
                ):
                    return
                if active_run_id and cs.run_id and cs.run_id != active_run_id:
                    return
                if not active_run_id:
                    active_run_id = cs.run_id
                    if active_run_id and self._chair_tasks.get(session_id) is current_task:
                        self._chair_run_ids[session_id] = active_run_id
                chair = session.get_expert_by_seat(chair_seat)
                if chair is None or not chair.active:
                    cs.status = "failed"
                    cs.error = f"Chair seat {chair_seat} is not an active seat."
                    cs.completed_at = _utcnow()
                    self.store.save(session)
                    self.manager.write_artifacts(session)
                    return
                if cs.status == "queued":
                    cs.status = "running"
                    self.store.save(session)
                round_number = session.current_round_number

            provider_mode = self.manager.config.provider_mode
            fallback = self.manager.config.expert_timeout_s
            timeout_s = resolve_timeout(
                chair, fallback if fallback and fallback > 0 else None, provider_mode,
            )
            if (
                session_id in self._pending_chair
                or (active_run_id and active_run_id in self._cancelled_chair_runs)
            ):
                self._pending_chair.discard(session_id)
                await self._mark_chair_cancelled(session_id, run_id=active_run_id)
                return
            event = asyncio.Event()
            if self._chair_tasks.get(session_id) is current_task:
                self._chair_events[session_id] = event
            if (
                session_id in self._pending_chair
                or (active_run_id and active_run_id in self._cancelled_chair_runs)
            ):
                event.set()
            cancel_token = cancel_event_var.set(event)
            gateway_token = gateway_client_var.set(self.gateway)
            # Chair progress is not persisted — the card shows queued/running only.
            progress_token = progress_var.set(lambda line: None)
            wall0 = time.perf_counter()
            participant = participant_for(chair, provider_mode)
            take = await participant.ask(packet, round_number, timeout_s)
            await self._land_chair(
                session_id, take, time.perf_counter() - wall0, run_id=active_run_id,
            )
        except asyncio.CancelledError:
            await self._mark_chair_cancelled(session_id, run_id=active_run_id)
            return
        except Exception as exc:
            await self._mark_chair_failed(
                session_id, friendly_error_message(exc), run_id=active_run_id,
            )
            return
        finally:
            if cancel_token is not None:
                cancel_event_var.reset(cancel_token)
            if gateway_token is not None:
                gateway_client_var.reset(gateway_token)
            if progress_token is not None:
                progress_var.reset(progress_token)
            if event is not None and self._chair_events.get(session_id) is event:
                self._chair_events.pop(session_id, None)
            if self._chair_tasks.get(session_id) is current_task:
                self._chair_tasks.pop(session_id, None)
            if active_run_id and self._chair_run_ids.get(session_id) == active_run_id:
                self._chair_run_ids.pop(session_id, None)
            if active_run_id:
                self._cancelled_chair_runs.discard(active_run_id)

    async def _land_chair(
        self, session_id: str, take: Take, elapsed_s: float, run_id: str = ""
    ) -> None:
        async with self.locks.hold(session_id):
            session = self.store.load(session_id)
            if session is None:
                return
            cs = session.chair_synthesis
            if (
                session.status != SessionStatus.SUMMARIZING
                or cs is None
                or (run_id and cs.run_id and cs.run_id != run_id)
                or cs.status not in ("queued", "running")
            ):
                # Cancelled, superseded by a newer run, or wrapped while the
                # provider was thinking. Must never clobber a newer run or a
                # finished session (SC-01).
                return
            cs.elapsed_s = take.elapsed_s if take.elapsed_s is not None else round(elapsed_s, 3)
            cs.dispatch_id = take.dispatch_id or ""
            cs.stop_reason = take.stop_reason or ""
            cs.supervisor_only = take.supervisor_only or ""
            if take.status == TakeStatus.KEPT:
                probe = quarantine_raw_event_stream(Take(
                    seat=cs.chair_seat,
                    round_number=session.current_round_number,
                    content=take.content,
                    status=TakeStatus.KEPT,
                    supervisor_only=cs.supervisor_only,
                ))
                cs.supervisor_only = probe.supervisor_only
                if probe.status == TakeStatus.KEPT and probe.content.strip():
                    cs.content = probe.content
                    cs.status = "done"
                    cs.error = ""
                else:
                    cs.content = probe.content
                    cs.status = "failed"
                    cs.error = probe.content or "Chair synthesis produced no content."
            else:
                cs.content = take.content or ""
                cs.status = "failed"
                cs.error = take.content or "Chair synthesis produced no content."
            cs.completed_at = _utcnow()
            self.store.save(session)
            self.manager.write_artifacts(session)

    async def _mark_chair_cancelled(self, session_id: str, run_id: str = "") -> None:
        dispatch_id = ""
        async with self.locks.hold(session_id):
            session = self.store.load(session_id)
            if session is None or session.status != SessionStatus.SUMMARIZING:
                return
            cs = session.chair_synthesis
            if (
                cs is None
                or (run_id and cs.run_id and cs.run_id != run_id)
                or cs.status not in ("queued", "running", "awaiting_relay")
            ):
                return
            dispatch_id = cs.dispatch_id
            cs.status = "cancelled"
            cs.stop_reason = "cancelled"
            cs.error = "Cancelled by supervisor."
            cs.completed_at = _utcnow()
            self.store.save(session)
            self.manager.write_artifacts(session)
        if self.gateway is not None and dispatch_id:
            await self.gateway.stop(dispatch_id)

    async def _mark_chair_failed(
        self, session_id: str, message: str, run_id: str = ""
    ) -> None:
        async with self.locks.hold(session_id):
            session = self.store.load(session_id)
            if session is None or session.status != SessionStatus.SUMMARIZING:
                return
            cs = session.chair_synthesis
            if (
                cs is None
                or (run_id and cs.run_id and cs.run_id != run_id)
                or cs.status not in ("queued", "running")
            ):
                return
            cs.status = "failed"
            cs.error = message
            cs.stop_reason = cs.stop_reason or "error"
            cs.completed_at = _utcnow()
            self.store.save(session)
            self.manager.write_artifacts(session)

    async def _replace_take(self, session_id: str, round_number: int, take: Take) -> None:
        async with self.locks.hold(session_id):
            session = self.store.load(session_id)
            if session is None or session.status != SessionStatus.ACTIVE or not session.rounds:
                return
            rnd = session.rounds[-1]
            if rnd.number != round_number or rnd.curation is not None:
                return
            if not take.run_state:
                if take.status == TakeStatus.KEPT:
                    take.run_state = "done"
                elif "cancelled" in (take.content or ""):
                    take.run_state = "cancelled"
                else:
                    take.run_state = "failed"
            exposure = self._exposure.get((session_id, round_number), {})
            if take.seat in exposure and not take.declassified:
                take.restricted_tags_seen = list(exposure[take.seat])
            for index, existing in enumerate(rnd.takes):
                if existing.seat == take.seat:
                    rnd.takes[index] = take
                    break
            self.store.save(session)

    async def _mark_cancelled(self, session_id: str, round_number: int, seat: int) -> None:
        dispatch_id = ""
        async with self.locks.hold(session_id):
            session = self.store.load(session_id)
            if session is None or session.status != SessionStatus.ACTIVE or not session.rounds:
                return
            rnd = session.rounds[-1]
            if rnd.number != round_number or rnd.curation is not None:
                return
            for take in rnd.takes:
                if take.seat != seat:
                    continue
                dispatch_id = take.dispatch_id
                if take.run_state in ("queued", "running", "awaiting_relay", ""):
                    take.status = TakeStatus.FAILED
                    take.content = f"[ERROR] Expert {seat}: cancelled"
                    take.run_state = "cancelled"
                    take.stop_reason = "cancelled"
                break
            self.store.save(session)
        if self.gateway is not None and dispatch_id:
            await self.gateway.stop(dispatch_id)


async def recover_on_startup(store, gateway=None, artifacts_dir=None) -> int:
    """Mark leftover running seats FAILED, stop dispatches, and sweep staging dirs.

    Returns how many seats/chair runs were recovered. An empty ``run_state`` is a
    finished inline take and is left alone.
    """
    if artifacts_dir:
        from conference_engine.stenographer import cleanup_stale_staging
        cleanup_stale_staging(artifacts_dir)
    if store is None:
        return 0
    recovered = 0
    for session_id in store.list_sessions():
        session = store.load(session_id)
        if session is None:
            continue
        changed = False
        dispatch_ids: list[str] = []
        for rnd in session.rounds:
            for take in rnd.takes:
                if take.run_state not in ("queued", "running"):
                    continue
                if take.dispatch_id:
                    dispatch_ids.append(take.dispatch_id)
                take.status = TakeStatus.FAILED
                take.content = f"[ERROR] Expert {take.seat}: interrupted by restart"
                take.run_state = "failed"
                take.stop_reason = "restart"
                changed = True
                recovered += 1
        cs = session.chair_synthesis
        if cs is not None and cs.status in ("queued", "running"):
            if cs.dispatch_id:
                dispatch_ids.append(cs.dispatch_id)
            cs.status = "failed"
            cs.stop_reason = "interrupted_restart"
            cs.error = "Interrupted by server restart — run Chair Synthesis again."
            changed = True
            recovered += 1
        # An awaiting_relay chair survives a restart untouched: the supervisor's
        # paste is still owed, exactly like a round relay take (SB-04 parity).
        if changed:
            store.save(session)
        if gateway is not None:
            for dispatch_id in dispatch_ids:
                await gateway.stop(dispatch_id)
    return recovered
