"""A raw CLI event stream is a failed take, not an opinion for the panel."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import conference_engine.expert_caller as ec
from conference_engine.expert_caller import call_experts
from conference_engine.gateway import GatewayClient, gateway_client_var
from conference_engine.models import Expert, Round, Session, TakeStatus
from conference_engine.packet_builder import build_packet

STREAM = "\n".join([
    '{"type":"system","subtype":"init","qodercli_version":"1.1.86","model":"qmodel_latest"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"the answer"}]}}',
    '{"type":"result","subtype":"success","is_error":false,"result":"the answer"}',
])


def _panel_model():
    return [Expert(seat=1, alias="expert-1", model="mock/test")]


def test_model_stream_is_failed_and_stays_off_the_packet():
    async def raw(expert, packet, timeout_s=None):
        return STREAM

    # anonymity off: the guard must not depend on redaction.
    monkey = pytest.MonkeyPatch()
    monkey.setattr(ec, "_litellm_response", raw)
    try:
        takes = asyncio.run(
            call_experts(
                _panel_model(), "packet", 1, provider_mode="live", anonymity=False
            )
        )
    finally:
        monkey.undo()
    take = takes[0]
    assert take.status == TakeStatus.FAILED
    assert take.content == "[ERROR] Expert 1: raw event stream"
    assert take.supervisor_only == STREAM
    assert STREAM not in take.content
    assert "qodercli_version" not in take.content
    session = Session(
        anonymity=False,
        prompt="Discuss the brief.",
        experts=_panel_model(),
    )
    session.rounds = [Round(number=1, takes=[take])]
    packet = build_packet(session, 2)
    assert STREAM not in packet
    assert "qodercli_version" not in packet
    assert "qmodel_latest" not in packet
    assert take.content not in packet


def test_prose_and_plain_json_stay_kept():
    seen = {}

    async def reply(expert, packet, timeout_s=None):
        return seen["text"]

    monkey = pytest.MonkeyPatch()
    monkey.setattr(ec, "_litellm_response", reply)
    try:
        for text in (
            "A brainstorm needs a sharp question.",
            '{"answer":"ok"}',
            'The wire looks like {"type":"system"} but this sentence is prose.',
        ):
            seen["text"] = text
            takes = asyncio.run(
                call_experts(
                    _panel_model(), "packet", 1,
                    provider_mode="live", anonymity=True,
                )
            )
            assert takes[0].status == TakeStatus.KEPT
            assert takes[0].content == text
            assert takes[0].supervisor_only == ""
    finally:
        monkey.undo()


class _Script:
    def __init__(self, text: str):
        self.text = text

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}") if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/control/v1/dispatch":
            return httpx.Response(200, json={
                "dispatch_id": body["dispatch_id"], "state": "completed",
            })
        if path.endswith("/wait"):
            rows = [
                {
                    "dispatch_id": dispatch_id,
                    "ended": True,
                    "state": "completed",
                    "progress": "",
                }
                for dispatch_id in body.get("dispatch_ids", [])
            ]
            return httpx.Response(200, json={"dispatches": rows, "timed_out": False})
        if path.endswith("/result"):
            return httpx.Response(200, json={"text": self.text, "next_offset": None})
        if request.method == "GET" and path.startswith("/control/v1/dispatch/"):
            return httpx.Response(200, json={"state": "completed"})
        if path.endswith("/stop"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={})


@pytest.mark.asyncio
async def test_gateway_completed_stream_is_supervisor_only():
    script = _Script(STREAM)
    client = GatewayClient(
        "http://fake-gateway.test",
        "test-token",
        transport=httpx.MockTransport(script.handler),
    )
    expert = Expert(
        seat=4,
        alias="Qwen",
        model="gateway",
        kind="gateway",
        options={"machine_id": "hub", "surface_id": "room-qdr-qwen4", "timeout_s": 5},
    )
    token = gateway_client_var.set(client)
    try:
        takes = await call_experts(
            [expert], "packet", 1, provider_mode="live", anonymity=False, timeout_s=5,
        )
    finally:
        gateway_client_var.reset(token)
    take = takes[0]
    assert take.status == TakeStatus.FAILED
    assert take.content == "[ERROR] Expert 4: raw event stream"
    assert take.supervisor_only == STREAM
    assert take.run_state == "failed"
    other = Expert(seat=1, alias="Other", model="mock/test")
    session = Session(anonymity=False, prompt="Discuss.", experts=[expert, other])
    session.rounds = [Round(number=1, takes=[take])]
    packet = build_packet(session, 2)
    assert STREAM not in packet
    assert "qmodel_latest" not in packet
