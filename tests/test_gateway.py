"""Fake Gateway. Nothing here opens a socket."""

from __future__ import annotations

import json

import httpx
import pytest

from conference_engine.expert_caller import call_experts
from conference_engine.gateway import (
    BODY_CAP_BYTES,
    FORBIDDEN_DISPATCH_KEYS,
    GatewayClient,
    GatewayURLError,
    TRUNCATION_NOTE,
    _item_for,
    fit_instruction,
    gateway_client_var,
    offers_from_machines,
)
from conference_engine.models import Expert, Round, Session, TakeStatus
from conference_engine.packet_builder import build_packet

_STATES = ("completed", "failed", "rejected", "offline", "interrupted", "partial", "stopped")


class Script:
    """Records every request and answers from a small table."""

    def __init__(self, state="completed", text="hello from the seat", error_code="", pages=1):
        self.state = state
        self.text = text
        self.error_code = error_code
        self.pages = pages
        self.seen: list[tuple[str, str, dict]] = []
        self.dispatch_ids: list[str] = []
        self.fail_first = 0
        self.hang_wait = False
        self._wait_release = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}") if request.content else {}
        path = request.url.path
        self.seen.append((request.method, path, body))
        for key in FORBIDDEN_DISPATCH_KEYS:
            assert key not in body, key
        if request.method == "POST" and path == "/control/v1/dispatch":
            assert body.get("background") is True
            dispatch_id = body["dispatch_id"]
            self.dispatch_ids.append(dispatch_id)
            if self.fail_first:
                self.fail_first -= 1
                return httpx.Response(503, json={"state": "failed"})
            payload = {"dispatch_id": dispatch_id, "state": self.state}
            if self.error_code:
                payload["error"] = {"code": self.error_code, "reason": self.error_code}
            return httpx.Response(200, json=payload)
        if path.endswith("/wait"):
            assert body["timeout_seconds"] <= 50
            rows = []
            for dispatch_id in body.get("dispatch_ids", []):
                rows.append({
                    "dispatch_id": dispatch_id,
                    "ended": self.state in _STATES,
                    "state": self.state,
                    "progress": "working",
                })
            return httpx.Response(200, json={"dispatches": rows, "timed_out": False})
        if path.endswith("/stop"):
            return httpx.Response(200, json={"ok": True})
        if path.endswith("/result"):
            offset = int(request.url.params.get("offset", "0"))
            chunk = self.text[offset:offset + 1] if self.pages > 1 else self.text
            # Three explicit pages when asked: the text is split by the test.
            if self.pages > 1:
                parts = [self.text[i:i + 1] for i in range(self.pages)]
                # The test stores the whole reply in self.text and sets pages.
                size = max(1, len(self.text) // self.pages)
                start = offset
                piece = self.text[start:start + size]
                nxt = start + size if start + size < len(self.text) else None
                if piece == "" and nxt is None:
                    piece = ""
                return httpx.Response(200, json={"text": piece, "offset": start, "next_offset": nxt})
            return httpx.Response(200, json={"text": chunk if self.pages > 1 else self.text, "next_offset": None})
        if request.method == "GET" and path.startswith("/control/v1/dispatch/"):
            payload = {"state": self.state}
            if self.error_code:
                payload["error"] = {"code": self.error_code}
            return httpx.Response(200, json=payload)
        return httpx.Response(404, json={})


def _client(script: Script, *, send_room: bool = False) -> GatewayClient:
    return GatewayClient(
        "http://fake-gateway.test",
        "test-token",
        transport=httpx.MockTransport(script.handler),
        send_room=send_room,
    )


def _bodies(script: Script) -> list[dict]:
    return [body for _method, _path, body in script.seen]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", list(_STATES))
async def test_every_terminal_state(state):
    text = "paged-reply" if state in ("completed", "partial") else ""
    script = Script(state=state, text=text)
    outcome = await _client(script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=2, timeout_s=5,
    )
    assert all(body.get("background") is True for _m, path, body in script.seen if path == "/control/v1/dispatch")
    if state == "completed":
        assert outcome.ok is True
        assert outcome.content == text
    elif state == "partial":
        assert outcome.ok is False
        assert "partial" in outcome.content
        assert outcome.supervisor_only == text
        assert text not in outcome.content
    else:
        assert outcome.ok is False
        assert state in outcome.content
        assert outcome.content.startswith("[ERROR] Expert 2:")


@pytest.mark.asyncio
async def test_busy_is_an_error_code_on_rejected():
    script = Script(state="rejected", error_code="busy")
    outcome = await _client(script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=1, timeout_s=5,
    )
    assert outcome.ok is False
    assert outcome.error_code == "busy"
    assert "busy" in outcome.content
    assert "rejected" in outcome.content


@pytest.mark.asyncio
async def test_result_pages_across_three_pages():
    script = Script(state="completed", text="abc", pages=3)
    outcome = await _client(script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=1, timeout_s=5,
    )
    assert outcome.content == "abc"
    result_calls = [path for _m, path, _b in script.seen if path.endswith("/result")]
    assert len(result_calls) == 3


@pytest.mark.asyncio
async def test_stop_on_cancel_and_on_deadline():
    import asyncio

    class Hang(Script):
        async def handler(self, request):
            if request.url.path.endswith("/wait"):
                body = json.loads(request.content.decode() or "{}")
                self.seen.append((request.method, request.url.path, body))
                for key in FORBIDDEN_DISPATCH_KEYS:
                    assert key not in body
                await asyncio.sleep(30)
                return httpx.Response(200, json={"dispatches": [], "timed_out": True})
            return super().handler(request)

    cancel_script = Hang(state="running")
    event = asyncio.Event()

    async def trip():
        await asyncio.sleep(0.05)
        event.set()

    asyncio.create_task(trip())
    outcome = await _client(cancel_script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=4, timeout_s=30, cancel_event=event,
    )
    assert "cancelled" in outcome.content
    assert any(path.endswith("/stop") for _m, path, _b in cancel_script.seen)

    deadline_script = Hang(state="running")
    outcome = await _client(deadline_script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=4, timeout_s=0.2,
    )
    assert "timeout" in outcome.content
    assert any(path.endswith("/stop") for _m, path, _b in deadline_script.seen)


@pytest.mark.asyncio
async def test_background_true_and_forbidden_fields_never_sent():
    script = Script(state="completed", text="ok")
    await _client(script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=1, timeout_s=5,
    )
    dispatches = [body for method, path, body in script.seen if path == "/control/v1/dispatch"]
    assert dispatches
    for body in dispatches:
        assert body["background"] is True
        for key in ("conversation_id", "notify_kind", "notify_target"):
            assert key not in body
    for body in _bodies(script):
        for key in ("conversation_id", "notify_kind", "notify_target"):
            assert key not in body


@pytest.mark.asyncio
async def test_retry_uses_a_new_dispatch_id():
    script = Script(state="completed", text="retried")
    script.fail_first = 1
    outcome = await _client(script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=1, timeout_s=5,
    )
    assert outcome.ok is True
    assert len(script.dispatch_ids) == 2
    assert script.dispatch_ids[0] != script.dispatch_ids[1]


@pytest.mark.asyncio
async def test_room_true_only_when_advertised():
    advertised = {
        "machines": [{
            "machine_id": "hub",
            "name": "Studio",
            "connected": True,
            "surfaces": [
                {"id": "room-grk", "label": "Grok", "live": True, "room_capable": True},
                {"id": "cld-opus", "label": "Opus", "live": True, "room_capable": False},
            ],
        }]
    }
    listing = offers_from_machines(advertised)
    assert listing.send_room is True
    assert [offer.surface_id for offer in listing.offers] == ["room-grk"]
    script = Script(state="completed", text="room")
    await _client(script).ask(
        machine_id="hub", surface_id="room-grk", instruction="packet",
        seat=1, timeout_s=5, send_room=listing.send_room,
    )
    body = next(b for _m, path, b in script.seen if path == "/control/v1/dispatch")
    assert body["room"] is True

    fallback = {
        "machines": [{
            "machine_id": "hub",
            "name": "Studio",
            "connected": True,
            "surfaces": [
                {"id": "room-cld-opus", "label": "Opus", "live": True},
                {"id": "room-grk", "label": "Grok", "live": False},
                {"id": "cld-opus", "label": "Plain", "live": True},
            ],
        }]
    }
    plain = offers_from_machines(fallback)
    assert plain.send_room is False
    assert [offer.surface_id for offer in plain.offers] == ["room-cld-opus", "room-grk"]
    assert plain.offers[1].selectable is False
    script2 = Script(state="completed", text="plain")
    await _client(script2).ask(
        machine_id="hub", surface_id="room-cld-opus", instruction="packet",
        seat=1, timeout_s=5, send_room=plain.send_room,
    )
    body2 = next(b for _m, path, b in script2.seen if path == "/control/v1/dispatch")
    assert "room" not in body2


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["stopped", "interrupted", "partial"])
async def test_unfinished_text_is_supervisor_only_and_never_in_the_packet(state):
    secret = "PARTIAL-BODY the seat had written this before it stopped"
    script = Script(state=state, text=secret)
    expert = Expert(
        seat=1,
        alias="Opus",
        model="gateway",
        kind="gateway",
        options={"machine_id": "hub", "surface_id": "room-grk", "timeout_s": 5},
    )
    token = gateway_client_var.set(_client(script))
    try:
        takes = await call_experts(
            [expert],
            "packet",
            1,
            provider_mode="live",
            anonymity=True,
            timeout_s=5,
        )
    finally:
        gateway_client_var.reset(token)
    take = takes[0]
    assert take.status == TakeStatus.FAILED
    assert take.supervisor_only == secret
    assert secret not in take.content
    assert take.content.startswith("[ERROR] Expert 1:")
    other = Expert(seat=2, alias="Other", model="mock/test")
    session = Session(
        anonymity=True,
        prompt="Discuss the brief.",
        experts=[expert, other],
    )
    session.rounds = [Round(number=1, takes=[take])]
    packet = build_packet(session, 2)
    assert secret not in packet
    assert take.supervisor_only not in packet
    assert take.content not in packet


def test_wait_row_for_another_dispatch_is_not_returned():
    other = {"dispatch_id": "other", "state": "completed"}
    assert _item_for({"dispatches": [other]}, "mine") is None
    assert _item_for({"dispatches": [other, {"dispatch_id": "mine", "state": "stopped"}]}, "mine")["state"] == "stopped"
    assert _item_for({"dispatches": []}, "mine") is None
    assert _item_for({}, "mine") is None


def test_cleartext_refused_unless_test_fake():
    with pytest.raises(GatewayURLError):
        GatewayClient("http://127.0.0.1:8791", "tok")
    with pytest.raises(GatewayURLError):
        GatewayClient("http://hub.example", "tok")
    client = GatewayClient("http://fake-gateway.test", "tok", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    assert client.base_url.startswith("http://fake-gateway.test")
    https = GatewayClient("https://hub.example", "tok", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    assert https.base_url.startswith("https://")


def test_packet_truncates_oldest_compressed_context():
    old = "Round 1: " + ("a" * 8000)
    new = "Round 2: " + ("b" * 8000)
    instruction = (
        "=== OPENING ===\nhello\n"
        "=== ROLLING CONTEXT (older rounds — kept counts + notes) ===\n"
        f"{old}\n{new}\n"
        "=== INSTRUCTIONS ===\nanswer\n"
    )
    # Force the cap by pretending the JSON wrapper is huge.
    def make_body(text: str) -> dict:
        return {"instruction": text, "pad": "x" * (BODY_CAP_BYTES - 1000)}

    fitted = fit_instruction(instruction, make_body)
    assert TRUNCATION_NOTE in fitted
    assert "Round 1:" not in fitted or "Round 2:" in fitted
