"""Expert caller — async parallel LLM calls via LiteLLM SDK with mock mode."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Optional

from conference_engine.models import Expert, Take, TakeStatus
from conference_engine.identity import names_for_seat
from conference_engine.identity_pack import load_packs
from conference_engine.participants import (
    apply_anonymity,
    participant_for,
    quarantine_raw_event_stream,
    resolve_timeout,
)

DEFAULT_EXPERT_TIMEOUT_S = 120.0


async def call_experts(
    experts: list[Expert],
    packet: str,
    round_number: int,
    provider_mode: str = "mock",
    timeout_s: Optional[float] = DEFAULT_EXPERT_TIMEOUT_S,
    *,
    anonymity: bool = True,
    on_take: Optional[Callable[[Take], Awaitable[None]]] = None,
    identity_packs: Optional[list[str]] = None,
    listing=None,
    never_redact: Optional[list[str]] = None,
    all_experts: Optional[list[Expert]] = None,
    packet_by_seat: Optional[dict[int, str]] = None,
) -> list[Take]:
    """Send packet to all active experts in parallel; return their takes.

    C5 fix: tasks are zipped to the *filtered* active-expert list so that
    error attribution always targets the correct seat, even when the caller
    passes a list containing excused (inactive) experts.

    BL-019: each call is bounded by ``timeout_s``. Without it one hung provider
    stalls the whole ``gather`` and the round never returns — the supervisor
    just watches a spinner. A timed-out expert yields a FAILED take and the
    round proceeds with the rest of the panel. Pass ``None`` to disable.

    BL-023: error and timeout takes are FAILED, never KEPT, so a
    "provider error" line can never be broadcast to the panel as an opinion.

    ``all_experts`` is the full roster used for sibling-name masking when the
    caller dispatches one seat at a time. ``packet_by_seat`` overrides the
    shared packet per seat (per-seat egress filtering).
    """
    active = [e for e in experts if e.active]
    # The task running this round. A seat-level CancelledError must not be
    # confused with cancellation of the round itself (review S5).
    round_task = asyncio.current_task()
    loaded_packs = load_packs(identity_packs or [])
    roster = all_experts if all_experts is not None else active
    names_by_seat = {expert.seat: names_for_seat(expert, listing) for expert in roster}

    async def _one(expert: Expert) -> Take:
        seat_timeout = resolve_timeout(expert, timeout_s, provider_mode)
        seat_packet = (
            packet_by_seat.get(expert.seat, packet) if packet_by_seat else packet
        )
        # A gateway seat stops its own dispatch on the deadline. An outer
        # wait_for would cancel that and drop the dispatch id.
        gateway_seat = provider_mode != "mock" and (expert.kind or "model") == "gateway"
        take = await _call_with_timeout(
            expert,
            seat_packet,
            round_number,
            provider_mode,
            seat_timeout,
            round_task,
            bound=not gateway_seat,
        )
        others: list[str] = []
        for seat, seat_names in names_by_seat.items():
            if seat != expert.seat:
                others.extend(seat_names)
        take = quarantine_raw_event_stream(take)
        take = apply_anonymity(
            take,
            anonymity,
            expert.seat,
            expert=expert,
            listing=listing,
            packs=loaded_packs,
            other_names=others,
            never_redact=never_redact,
        )
        if on_take is not None:
            await on_take(take)
        return take

    tasks = [_one(expert) for expert in active]
    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        # The round task was cancelled. Do not turn that into stored takes.
        raise
    if round_task is not None and round_task.cancelling():
        raise asyncio.CancelledError()
    takes = []
    for i, result in enumerate(results):
        if isinstance(result, asyncio.CancelledError):
            # A single seat was cancelled; the round itself was not.
            takes.append(_cancelled_take(active[i], round_number))
        elif isinstance(result, BaseException):
            expert = active[i]  # C5: index into filtered list, not raw input
            takes.append(Take(
                seat=expert.seat,
                round_number=round_number,
                # C2: no alias in take content — seat number only
                content=_error_content(expert.seat, result, timeout_s),
                status=TakeStatus.FAILED,
            ))
        else:
            takes.append(result)
    return takes


def _cancelled_take(expert: Expert, round_number: int) -> Take:
    """FAILED take for a seat whose call was cancelled. No alias (C2)."""
    return Take(
        seat=expert.seat,
        round_number=round_number,
        content=f"[ERROR] Expert {expert.seat}: cancelled",
        status=TakeStatus.FAILED,
    )


def _error_content(seat: int, exc: BaseException, timeout_s: Optional[float]) -> str:
    """Seat-attributed failure line. Never contains the expert alias (C2)."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return f"[ERROR] Expert {seat}: provider timeout after {timeout_s}s"
    from conference_engine.gateway import friendly_error_message
    return f"[ERROR] Expert {seat}: provider error — {friendly_error_message(exc)}"


async def _call_with_timeout(
    expert: Expert,
    packet: str,
    round_number: int,
    provider_mode: str,
    timeout_s: Optional[float],
    round_task: Optional[asyncio.Task] = None,
    *,
    bound: bool = True,
) -> Take:
    """Bound a single expert call. Cancels the task when the deadline passes.

    A CancelledError that belongs to this seat (the round is still running)
    becomes a FAILED take labelled cancelled. A CancelledError that belongs
    to the round is re-raised so the round is not committed.

    ``bound`` is false for a gateway seat: the adapter applies the deadline
    and calls stop itself. ``timeout_s`` is still passed through.
    """
    try:
        coro = _call_single(expert, packet, round_number, provider_mode, timeout_s)
        if timeout_s is None or not bound:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout_s)
    except asyncio.CancelledError:
        if round_task is not None and round_task.cancelling():
            raise
        return _cancelled_take(expert, round_number)


async def _call_single(
    expert: Expert,
    packet: str,
    round_number: int,
    provider_mode: str,
    timeout_s: Optional[float] = None,
) -> Take:
    """Call one seat through the participant interface.

    The signature stays stable: safety tests replace this function, and they
    replace ``_litellm_response`` for the model path.
    """
    participant = participant_for(expert, provider_mode)
    return await participant.ask(packet, round_number, timeout_s)


async def _mock_response(expert: Expert, packet: str, round_number: int) -> str:
    """Deterministic mock response for testing without API keys.

    C2 fix: never embed expert.alias in the take body — mock content must be
    anonymity-safe so that generated-take packets don't leak identity.
    """
    await asyncio.sleep(0.01)
    prompt_preview = packet[:80].replace("\n", " ")
    return (
        f"[Mock take — seat {expert.seat}, round {round_number}]\n"
        f"Received packet starting: \"{prompt_preview}...\"\n"
        f"My analysis: This is a simulated response for testing the round loop. "
        f"From seat {expert.seat}, I suggest we consider the trade-offs carefully."
    )


async def _litellm_response(
    expert: Expert, packet: str, timeout_s: Optional[float] = None
) -> str:
    """Call LiteLLM SDK in-process. Provider/model from config — never hardcoded.

    BL-019: the timeout is also handed to LiteLLM so the HTTP request itself is
    abandoned. asyncio.wait_for alone cancels the awaiting task but can leave
    the provider connection hanging.
    """
    import litellm

    kwargs = {
        "model": expert.model,
        "messages": [{"role": "user", "content": packet}],
        "temperature": 0.7,
        "max_tokens": 2000,
    }
    if timeout_s is not None:
        kwargs["timeout"] = timeout_s
    api_base = (expert.options or {}).get("api_base")
    if api_base:
        kwargs["api_base"] = api_base

    response = await litellm.acompletion(**kwargs)
    return response.choices[0].message.content or ""
