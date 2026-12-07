"""Participant interface. Mock and model sit behind it; gateway does too.

``prepare`` validates a seat and, for a local server, checks that it answers.
It never spends a completion and never opens a chat. A failing prepare is
shown to the supervisor. Nothing here silently substitutes a mock.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

import httpx

from conference_engine.models import Expert, Take, TakeStatus


class PrepareError(Exception):
    """The seat cannot be used. The message is safe to show in the form."""


@dataclass(frozen=True)
class Capabilities:
    """What a seat can do in v1. ``tools`` is false for every kind."""

    stateless: bool
    streams: bool
    progress: bool
    tools: bool
    priced: bool


_MOCK_CAPS = Capabilities(True, False, False, False, False)
_MODEL_CAPS = Capabilities(True, False, False, False, True)
_GATEWAY_CAPS = Capabilities(True, False, True, False, False)


def looks_like_raw_event_stream(text: str) -> bool:
    """True when ``text`` is NDJSON of typed events, not a prose take.

    Every non-empty line must be a JSON object with a string ``type``,
    and the text must start with ``{"type":``.
    """
    raw = (text or "").lstrip("\ufeff \t\r\n")
    if not raw.startswith('{"type":'):
        return False
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        if not line.startswith("{"):
            return False
        try:
            obj = json.loads(line)
        except ValueError:
            return False
        if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
            return False
    return True


def quarantine_raw_event_stream(take: Take) -> Take:
    """A raw CLI event stream is FAILED. The panel never receives it.

    The original text stays on ``supervisor_only``. Idempotent.
    """
    if take.status != TakeStatus.KEPT:
        return take
    raw = take.content or ""
    if not looks_like_raw_event_stream(raw):
        return take
    previous = (take.supervisor_only or "").strip()
    take.supervisor_only = raw if not previous else f"{raw}\n{previous}"
    take.status = TakeStatus.FAILED
    take.content = f"[ERROR] Expert {take.seat}: raw event stream"
    if (take.run_state or "") in ("", "done"):
        take.run_state = "failed"
    return take


def _take_from_text(expert: Expert, round_number: int, content: object) -> Take:
    """A blank reply is FAILED. The line names the seat, never the alias."""
    text = content if isinstance(content, str) else ""
    if not text.strip():
        return Take(
            seat=expert.seat,
            round_number=round_number,
            content=f"[ERROR] Expert {expert.seat}: empty reply",
            status=TakeStatus.FAILED,
        )
    return quarantine_raw_event_stream(
        Take(seat=expert.seat, round_number=round_number, content=text)
    )


class MockParticipant:
    kind = "mock"
    capabilities = _MOCK_CAPS

    def __init__(self, expert: Expert):
        self.expert = expert

    async def prepare(self, listing=None) -> None:
        return None

    async def ask(self, packet: str, round_number: int, timeout_s: Optional[float]) -> Take:
        from conference_engine import expert_caller

        content = await expert_caller._mock_response(self.expert, packet, round_number)
        return _take_from_text(self.expert, round_number, content)

    async def cancel(self) -> None:
        return None

    async def close(self) -> None:
        return None


class ModelParticipant:
    kind = "model"
    capabilities = _MODEL_CAPS

    def __init__(self, expert: Expert):
        self.expert = expert

    async def prepare(self, listing=None) -> None:
        """A local server is reachable when any HTTP response comes back.

        There is no vendor completion here. A missing ``api_base`` means the
        call goes to the configured LiteLLM route at ask time, same as before.
        """
        api_base = (self.expert.options or {}).get("api_base")
        if not api_base:
            return None
        url = str(api_base)
        if not url.startswith(("http://", "https://")):
            raise PrepareError(
                f"Expert {self.expert.seat}: api_base is not an http(s) URL."
            )
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                await client.get(url)
        except httpx.HTTPError as exc:
            raise PrepareError(
                f"Expert {self.expert.seat}: local server not reachable ({type(exc).__name__})."
            ) from exc
        return None

    async def ask(self, packet: str, round_number: int, timeout_s: Optional[float]) -> Take:
        from conference_engine import expert_caller

        content = await expert_caller._litellm_response(self.expert, packet, timeout_s)
        return _take_from_text(self.expert, round_number, content)

    async def cancel(self) -> None:
        return None

    async def close(self) -> None:
        return None


class GatewayParticipant:
    kind = "gateway"
    capabilities = _GATEWAY_CAPS

    def __init__(self, expert: Expert):
        self.expert = expert

    async def prepare(self, listing=None) -> None:
        options = self.expert.options or {}
        machine_id = str(options.get("machine_id") or "")
        surface_id = str(options.get("surface_id") or "")
        if not machine_id or not surface_id:
            raise PrepareError(
                f"Expert {self.expert.seat}: a gateway seat needs a machine and a surface."
            )
        if listing is None:
            return None
        key = f"{machine_id}~{surface_id}"
        offer = next((item for item in listing.offers if item.key == key), None)
        if offer is None or not offer.selectable:
            raise PrepareError(
                f"Expert {self.expert.seat}: that Gateway surface is offline or not offered."
            )
        return None

    async def ask(self, packet: str, round_number: int, timeout_s: Optional[float]) -> Take:
        from conference_engine.gateway import cancel_event_var, gateway_client_var, progress_var

        client = gateway_client_var.get()
        seat = self.expert.seat
        if client is None:
            return Take(
                seat=seat,
                round_number=round_number,
                content=f"[ERROR] Expert {seat}: gateway is not configured",
                status=TakeStatus.FAILED,
                run_state="failed",
            )
        options = self.expert.options or {}
        outcome = await client.ask(
            machine_id=str(options.get("machine_id") or ""),
            surface_id=str(options.get("surface_id") or ""),
            instruction=packet,
            seat=seat,
            timeout_s=timeout_s,
            cancel_event=cancel_event_var.get(),
            on_progress=progress_var.get(),
            send_room=bool(options.get("send_room")),
        )
        text = outcome.content or ""
        if outcome.ok and text.strip():
            status = TakeStatus.KEPT
            run_state = "done"
            content = text
        else:
            status = TakeStatus.FAILED
            content = text.strip() or f"[ERROR] Expert {seat}: empty reply"
            run_state = "cancelled" if "cancelled" in content else "failed"
        return quarantine_raw_event_stream(Take(
            seat=seat,
            round_number=round_number,
            content=content,
            status=status,
            elapsed_s=outcome.elapsed_s,
            dispatch_id=outcome.dispatch_id,
            stop_reason=outcome.stop_reason,
            supervisor_only=outcome.supervisor_only,
            run_state=run_state,
        ))

    async def cancel(self) -> None:
        from conference_engine.gateway import cancel_event_var

        event = cancel_event_var.get()
        if event is not None:
            event.set()

    async def close(self) -> None:
        return None


class RelayParticipant:
    """Slice B §4: a web-chat seat the supervisor drives by hand.

    No provider call ever happens. ``ask`` arms the take as PENDING /
    ``awaiting_relay``; the paste-back route lands the real content. The
    packet is rebuilt server-side for the supervisor to copy — it is never
    stored on the take.
    """

    kind = "relay"
    capabilities = _MOCK_CAPS

    def __init__(self, expert: Expert):
        self.expert = expert

    async def prepare(self, listing=None) -> None:
        return None

    async def ask(self, packet: str, round_number: int, timeout_s: Optional[float]) -> Take:
        return Take(
            seat=self.expert.seat,
            round_number=round_number,
            content="",
            status=TakeStatus.PENDING,
            run_state="awaiting_relay",
        )

    async def cancel(self) -> None:
        return None

    async def close(self) -> None:
        return None


def participant_for(expert: Expert, provider_mode: str):
    """Mock mode forces the mock participant, including a gateway-shaped seat.

    A relay seat is the exception: it is a manual workflow, not a provider,
    so it stays a relay even in mock mode.
    """
    if (expert.kind or "model") == "relay":
        return RelayParticipant(expert)
    if provider_mode == "mock" or (expert.kind or "model") == "mock":
        return MockParticipant(expert)
    if (expert.kind or "model") == "gateway":
        return GatewayParticipant(expert)
    return ModelParticipant(expert)


def resolve_timeout(
    expert: Expert, fallback: Optional[float], provider_mode: str
) -> Optional[float]:
    """Per-seat deadline. A picker value wins, capped at 1200s.

    ``<= 0`` means no bound. A gateway seat with no picker value gets 600s
    and does not inherit the 120s model default. Mock mode keeps the fallback.
    """
    raw = (expert.options or {}).get("timeout_s", None)
    if raw is not None and raw != "":
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = None
        else:
            if value <= 0:
                return None
            return min(value, 1200.0)
    kind = expert.kind or "model"
    if provider_mode != "mock" and kind == "gateway":
        return 600.0
    return fallback


def apply_anonymity(
    take: Take,
    anonymity: bool,
    seat: int,
    *,
    expert: Optional[Expert] = None,
    listing=None,
    packs=None,
    other_names: Optional[list[str]] = None,
    never_redact: Optional[list[str]] = None,
) -> Take:
    """Redact a KEPT reply when the session is anonymous.

    FAILED text stays exact, so a cancel or a timeout line is not rewritten.
    A redaction that leaves nothing becomes an empty-reply failure. The
    original answer is kept for the supervisor and is not part of ``content``.
    """
    if not anonymity or take.status != TakeStatus.KEPT:
        return take
    from conference_engine.identity import names_for_seat, redact_answer
    from conference_engine.identity_pack import load_packs

    names = names_for_seat(expert, listing)
    # ``packs`` is a list of pack names, or already-loaded pack objects.
    if packs and not isinstance(packs[0], str):
        loaded = list(packs)
    else:
        loaded = load_packs([str(name) for name in (packs or [])])
    kept, changed = redact_answer(
        take.content,
        names=names,
        seat=seat,
        packs=loaded,
        other_names=other_names,
        never_redact=never_redact,
    )
    if not changed:
        return take
    original = take.content
    extra = take.supervisor_only
    take.supervisor_only = original if not extra else f"{original}\n{extra}"
    take.identity_redacted = True
    if not kept.strip():
        take.status = TakeStatus.FAILED
        take.content = f"[ERROR] Expert {seat}: empty reply"
        if take.run_state in ("", "done"):
            take.run_state = "failed"
        return take
    take.content = kept
    return take
