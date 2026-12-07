"""Anonymity is applied in code. The preamble never asks a seat to name itself."""

from __future__ import annotations

import json

import httpx
import pytest

from conference_engine.expert_caller import call_experts
from conference_engine.gateway import GatewayClient, gateway_client_var
from conference_engine.identity import (
    compile_names,
    names_for_seat,
    redact_answer,
    room_preamble_lines,
)
from conference_engine.models import (
    Expert,
    Round,
    Session,
    Take,
    TakeStatus,
)
from conference_engine.packet_builder import build_packet
from conference_engine.participants import apply_anonymity
from conference_engine.stenographer import build_minutes, build_transcript


def _grok() -> Expert:
    return Expert(
        seat=1,
        alias="Grok",
        model="xai/grok-4.7",
        options={"label": "Grok 4.7", "vendor": "xai"},
    )


def _claude() -> Expert:
    return Expert(
        seat=2,
        alias="Claude Opus 5.5",
        model="anthropic/claude-opus-5.5",
        options={"label": "Claude Opus 5.5", "vendor": "anthropic"},
    )


def _redact(text: str, expert: Expert, others: list[Expert] | None = None) -> tuple[str, bool]:
    other_names: list[str] = []
    for seat in others or []:
        other_names.extend(names_for_seat(seat))
    return redact_answer(
        text,
        names=names_for_seat(expert),
        seat=expert.seat,
        other_names=other_names,
    )


def test_preamble_is_only_the_working_rules():
    lines = room_preamble_lines()
    blob = " ".join(lines).lower()
    assert "moderated brainstorm" in blob
    assert "plain text" in blob
    assert "tools" in blob
    assert "files" in blob
    assert "commands" in blob
    assert "messages" in blob
    assert "sign" not in blob
    assert "prefix" not in blob
    assert "agency" not in blob
    assert "name" not in blob


def test_name_variants_drop_version_and_skip_short_or_generic_words():
    names = compile_names([
        "Claude Opus 5.5", "AI", "the", "max", "pro", "mini", "preview",
        "high", "low", "medium", "code", "v2", "4.7",
    ])
    folded = {name.casefold() for name in names}
    assert "Claude Opus 5.5" in names
    assert "Claude Opus" in names
    assert "Claude" in names
    assert "Opus" in names
    for dropped in (
        "ai", "the", "max", "pro", "mini", "preview", "high", "low",
        "medium", "code", "v2", "4.7", "5.5",
    ):
        assert dropped not in folded
    assert all(len(name) >= 3 for name in names)


def test_vendor_is_not_an_own_name_model_and_surface_are():
    names = names_for_seat(_grok())
    folded = {name.casefold() for name in names}
    assert "grok" in folded
    assert "grok 4.7" in folded
    assert "xai/grok-4.7" in folded
    assert "xai" not in folded
    assert "4.7" not in folded


def test_own_name_redaction_leaves_other_products():
    text = (
        "As Grok, Claude Code is the wrong tool here.\n"
        "I'm Grok.\n"
        "I am Grok 4.7.\n"
        "Grok here.\n"
        "Claude Code stays in this paragraph.\n"
    )
    kept, changed = _redact(text, _grok(), others=[_claude()])
    assert changed
    assert "As Expert 1," in kept
    assert "I'm Expert 1." in kept
    assert "I am Expert 1." in kept
    assert "Expert 1 here." in kept
    assert "Claude Code" in kept
    assert "Grok" not in kept


_MARKDOWN = [
    "\n\n**Qwen:**\n\nhello from the seat",
    "> Qwen:\nhello from the seat",
    "`Qwen:`\nhello from the seat",
    "*Qwen:*\nhello from the seat",
    "__Qwen:__\nhello from the seat",
    "__Qwen__:\nhello from the seat",
    "Qwen:\nhello from the seat",
    "\r\nQwen: hello from the seat",
]


def test_markdown_variants_leading_blanks_and_trailing_signature():
    expert = Expert(seat=3, alias="Qwen", model="qwen/qwen3", options={"label": "Qwen"})
    for reply in _MARKDOWN:
        kept, changed = _redact(reply, expert)
        assert changed, reply
        assert kept == "hello from the seat", reply
    trailed, changed = _redact("hello from the seat\n\n— Qwen\n", expert)
    assert changed
    assert trailed == "hello from the seat"
    blank_led, changed = _redact("\n\n**Qwen:**\n\nhello from the seat\n\nQwen\n", expert)
    assert changed
    assert blank_led == "hello from the seat"


def test_strip_leaves_nothing_fails_the_take():
    expert = _grok()
    take = Take(seat=1, round_number=1, content="\n\n**Grok:**\n", status=TakeStatus.KEPT)
    out = apply_anonymity(take, True, 1, expert=expert)
    assert out.status == TakeStatus.FAILED
    assert out.content == "[ERROR] Expert 1: empty reply"
    assert out.identity_redacted
    assert "Grok" in out.supervisor_only


def test_supervisor_keeps_the_original_and_the_marker():
    expert = _grok()
    take = apply_anonymity(
        Take(seat=1, round_number=1, content="I'm Grok. Claude Code stays.", status=TakeStatus.KEPT),
        True,
        1,
        expert=expert,
        other_names=names_for_seat(_claude()),
    )
    assert take.content == "I'm Expert 1. Claude Code stays."
    assert take.identity_redacted
    assert take.supervisor_only == "I'm Grok. Claude Code stays."
    session = Session(
        anonymity=True,
        prompt="Brief.",
        experts=[expert, _claude()],
    )
    session.rounds = [Round(number=1, takes=[take])]
    transcript = build_transcript(session)
    assert "identity redacted" in transcript
    assert "I'm Grok." in transcript
    assert "not sent to the panel" in transcript
    packet = build_packet(session, 2)
    assert "I'm Expert 1." in packet
    assert "Claude Code stays." in packet
    assert "I'm Grok." not in packet
    assert take.supervisor_only not in packet


def test_anonymity_off_labels_seat_and_does_not_ask_for_a_name():
    expert = Expert(
        seat=1, alias="Opus", model="anthropic/claude",
        options={"label": "Opus seat"},
    )
    take = Take(seat=1, round_number=1, content="hello from the seat", status=TakeStatus.KEPT)
    out = apply_anonymity(take, False, 1, expert=expert)
    assert out.content == "hello from the seat"
    assert out.supervisor_only == ""
    assert not out.identity_redacted

    session = Session(
        anonymity=False,
        prompt="Discuss the brief.",
        experts=[expert],
    )
    session.rounds = [Round(number=1, takes=[out])]
    packet = build_packet(session, 2)
    opening = build_packet(session, 1)
    assert "Seat 1 · Opus seat" in packet
    assert "hello from the seat" in packet
    assert "Expert 1" not in packet
    assert "Do not sign" not in packet
    assert "identity prefix" not in packet
    assert "Answer in plain text only." in packet
    assert "Answer in plain text only." in opening
    transcript = build_transcript(session)
    assert "Seat 1 · Opus seat" in transcript


def test_label_format_is_a_per_session_setting():
    session = Session(
        anonymity=False,
        prompt="Discuss the brief.",
        label_format="[{n}] {name}",
        experts=[Expert(seat=4, alias="Qwen", model="qwen/qwen3", options={"label": "Qwen"})],
    )
    session.rounds = [Round(number=1, takes=[
        Take(seat=4, round_number=1, content="a real answer", status=TakeStatus.KEPT),
    ])]
    packet = build_packet(session, 2)
    transcript = build_transcript(session)
    assert "[4] Qwen" in packet
    assert "[4] Qwen" in transcript
    assert "Seat 4" not in packet


def test_anonymity_on_packet_says_expert_n_and_states_only_working_rules():
    session = Session(
        anonymity=True,
        prompt="Discuss the brief.",
        experts=[Expert(seat=1, alias="Opus", model="anthropic/claude")],
    )
    session.rounds = [Round(number=1, takes=[
        Take(seat=1, round_number=1, content="a real answer", status=TakeStatus.KEPT),
    ])]
    packet = build_packet(session, 2)
    opening = build_packet(session, 1)
    assert "Expert 1" in packet
    assert "Opus" not in packet
    assert "Do not sign" not in opening
    assert "identity prefix" not in opening
    assert "moderated brainstorm" in opening.lower()
    assert "plain text" in opening.lower()


def test_anonymity_change_is_in_the_minutes():
    session = Session(
        anonymity=False,
        prompt="Brief.",
        experts=[_grok()],
        anonymity_log=[{"on": False, "after_round": 1, "at": "2026-11-13T00:00:00+00:00"}],
    )
    session.rounds = [Round(number=1, takes=[
        Take(seat=1, round_number=1, content="kept this", status=TakeStatus.KEPT),
    ])]
    minutes = build_minutes(session)
    assert "Anonymity OFF after round 1 (2026-11-13T00:00:00+00:00)." in minutes


def test_listing_names_are_used_when_the_seat_record_is_thin():
    expert = Expert(
        seat=1,
        alias="seat",
        model="",
        kind="gateway",
        options={"machine_id": "hub", "surface_id": "room-1"},
    )

    class _Offer:
        machine_id = "hub"
        machine_label = "Studio"
        surface_id = "room-1"
        label = "Claude Opus 5.5"
        model_id = "anthropic/claude-opus-5.5"
        vendor = "anthropic"

    class _Listing:
        offers = [_Offer()]

    names = names_for_seat(expert, _Listing())
    folded = {name.casefold() for name in names}
    assert "Claude Opus 5.5" in names
    assert "Claude Opus" in names
    assert "Claude" in names
    assert "Opus" in names
    assert "anthropic/claude-opus-5.5" in names
    assert "room-1" in names
    assert "anthropic" not in folded
    assert "hub" not in folded
    assert "seat" not in folded
    assert "room" not in folded
    kept, changed = redact_answer(
        "As Claude, the plan holds.\n\n— Claude Opus",
        names=names,
        seat=1,
    )
    assert changed
    assert kept == "As Expert 1, the plan holds."
    assert "Claude" not in kept


def _completed_gateway(text: str) -> GatewayClient:
    """Fake Gateway. The dispatch is already terminal, so ask pages the result."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}") if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/control/v1/dispatch":
            return httpx.Response(
                200, json={"dispatch_id": body["dispatch_id"], "state": "completed"}
            )
        if path.endswith("/result"):
            return httpx.Response(200, json={"text": text, "next_offset": None})
        if request.method == "GET" and path.startswith("/control/v1/dispatch/"):
            return httpx.Response(200, json={"state": "completed"})
        return httpx.Response(404, json={})

    return GatewayClient(
        "http://fake-gateway.test",
        "test-token",
        transport=httpx.MockTransport(handler),
    )


async def test_wrapped_own_name_never_reaches_another_seat():
    expert = Expert(
        seat=1,
        alias="Qwen",
        model="gateway",
        kind="gateway",
        options={
            "machine_id": "hub",
            "surface_id": "room-qwen",
            "label": "Qwen",
            "timeout_s": 5,
        },
    )
    reply = "\n\n**Qwen:**\n\nthe plan is to ship on Friday\n\n— Qwen"
    token = gateway_client_var.set(_completed_gateway(reply))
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
    take = next(item for item in takes if item.seat == 1)
    assert take.status == TakeStatus.KEPT
    assert take.content == "the plan is to ship on Friday"
    assert "Qwen" not in take.content
    assert take.identity_redacted
    session = Session(
        anonymity=True,
        prompt="Discuss the brief.",
        experts=[expert, Expert(seat=2, alias="Other", model="mock/test")],
    )
    session.rounds = [Round(number=1, takes=[take])]
    packet = build_packet(session, 2)
    assert "the plan is to ship on Friday" in packet
    assert "Expert 1" in packet
    assert "Qwen" not in packet
    assert take.supervisor_only not in packet


# Any run of * _ ` ~ , any order and length, optional spaces, plus a blockquote.
_EMPHASIS_FORMS = [
    "***{token}:***",
    "___{token}:___",
    "**_{token}:_**",
    "`**{token}:**`",
    "> ***{token}:***",
]


def _emphasis_reply(form: str, token: str) -> str:
    """The form at line start, with the same form as a trailing signature line."""
    line = form.format(token=token)
    return f"{line} the plan is to ship on Friday\n\n{line}"


def _qwen_gateway() -> Expert:
    return Expert(
        seat=1,
        alias="Qwen",
        model="gateway",
        kind="gateway",
        options={
            "machine_id": "hub",
            "surface_id": "room-qwen",
            "label": "Qwen",
            "timeout_s": 5,
        },
    )


def _grok_gateway() -> Expert:
    return Expert(
        seat=1,
        alias="Grok",
        model="xai/grok-4.7",
        kind="gateway",
        options={
            "machine_id": "hub",
            "surface_id": "grok-build",
            "label": "Grok",
            "model_id": "xai/grok-4.7",
            "vendor": "xai",
            "timeout_s": 5,
        },
    )


async def _packet_for_gateway_reply(
    reply: str,
    *,
    identity_packs=None,
    expert: Expert | None = None,
    others: list[Expert] | None = None,
):
    if expert is None:
        expert = _qwen_gateway()
    if others is None:
        # Kind mock so the other seat contributes names and is not a live call.
        others = [Expert(seat=2, alias="Other", model="mock/test", kind="mock")]
    token = gateway_client_var.set(_completed_gateway(reply))
    try:
        takes = await call_experts(
            [expert, *others],
            "packet",
            1,
            provider_mode="live",
            anonymity=True,
            timeout_s=5,
            identity_packs=identity_packs,
        )
    finally:
        gateway_client_var.reset(token)
    take = next(item for item in takes if item.seat == expert.seat)
    session = Session(
        anonymity=True,
        prompt="Discuss the brief.",
        experts=[expert, *others],
    )
    session.rounds = [Round(number=1, takes=[take])]
    return take, build_packet(session, 2), build_transcript(session)


@pytest.mark.parametrize("form", _EMPHASIS_FORMS)
async def test_emphasis_run_own_name_never_reaches_the_packet(form):
    """Default config. The seat's own name, no identity pack."""
    reply = _emphasis_reply(form, "Qwen")
    take, packet, _transcript = await _packet_for_gateway_reply(reply)
    assert take.status == TakeStatus.KEPT
    assert take.content == "the plan is to ship on Friday"
    assert "Qwen" not in take.content
    assert "qwen" not in packet.casefold()
    assert take.identity_redacted
    assert take.supervisor_only == reply
    assert reply not in packet


@pytest.mark.parametrize("form", _EMPHASIS_FORMS)
async def test_emphasis_run_identity_pack_never_reaches_the_packet(form):
    """Identity pack on. ``CLD:`` is not this seat's own name."""
    reply = _emphasis_reply(form, "CLD")
    take, packet, _transcript = await _packet_for_gateway_reply(
        reply, identity_packs=["example_prefixes"]
    )
    assert take.status == TakeStatus.KEPT
    assert take.content == "the plan is to ship on Friday"
    assert "CLD" not in take.content
    assert "cld" not in packet.casefold()
    assert take.identity_redacted
    assert take.supervisor_only == reply
    assert reply not in packet


def _spaced_marks(count: int) -> str:
    """``count`` asterisks with a space between each, and none at the ends."""
    return " ".join("*" for _ in range(count))


async def test_whole_word_own_names_redact_in_the_packet():
    """Prose is whole-word replacement. Grammar patterns are not required."""
    reply = (
        "As Grok and I think we should ship on Friday. "
        "I'm Grok and the rest of the plan holds. "
        "GROK agrees with that. "
        "The model id is xai/grok-4.7 and the surface is grok-build. "
        "Qwen already said the same thing. "
        "Claude Code is the wrong tool here. "
        "The vendor xai is not a name."
    )
    qwen = Expert(
        seat=2,
        alias="Qwen",
        model="qwen/qwen3-max",
        kind="mock",
        options={"label": "Qwen", "vendor": "alibaba"},
    )
    take, packet, transcript = await _packet_for_gateway_reply(
        reply, expert=_grok_gateway(), others=[qwen],
    )
    assert take.status == TakeStatus.KEPT
    assert take.identity_redacted
    assert take.supervisor_only == reply
    assert take.content == (
        "As Expert 1 and I think we should ship on Friday. "
        "I'm Expert 1 and the rest of the plan holds. "
        "Expert 1 agrees with that. "
        "The model id is Expert 1 and the surface is Expert 1. "
        "Qwen already said the same thing. "
        "Claude Code is the wrong tool here. "
        "The vendor xai is not a name."
    )
    assert "grok" not in packet.casefold()
    assert "xai/grok-4.7" not in packet.casefold()
    assert "Qwen already said the same thing." in packet
    assert "Claude Code is the wrong tool here." in packet
    assert "The vendor xai is not a name." in packet
    assert reply not in packet
    assert "identity redacted" in transcript
    assert "As Grok and I think" in transcript
    assert "I'm Grok and" in transcript


async def test_qwen_prose_names_redact_and_another_seat_stays():
    reply = (
        "I am Qwen, and the plan holds. "
        "This is Qwen speaking. "
        "Grok can review the draft."
    )
    grok = Expert(
        seat=2,
        alias="Grok",
        model="xai/grok-4.7",
        kind="mock",
        options={"label": "Grok", "vendor": "xai"},
    )
    take, packet, transcript = await _packet_for_gateway_reply(
        reply, others=[grok],
    )
    assert take.status == TakeStatus.KEPT
    assert take.content == (
        "I am Expert 1, and the plan holds. "
        "This is Expert 1 speaking. "
        "Grok can review the draft."
    )
    assert "qwen" not in packet.casefold()
    assert "Grok can review the draft." in packet
    assert reply not in packet
    assert take.supervisor_only == reply
    assert "identity redacted" in transcript
    assert "I am Qwen, and" in transcript


async def test_long_signature_under_many_marker_layers_peels():
    """Six spaced marker layers. The old peel stopped at four."""
    marks = _spaced_marks(6)
    lead = f"{marks} Qwen: {marks}"
    trail = f"{marks} Qwen {marks}"
    reply = f"{lead}\n\nthe plan is to ship on Friday\n\n{trail}\n"
    take, packet, _transcript = await _packet_for_gateway_reply(reply)
    assert take.status == TakeStatus.KEPT
    assert take.content == "the plan is to ship on Friday"
    assert "qwen" not in packet.casefold()
    assert take.identity_redacted
    assert take.supervisor_only == reply
    assert reply not in packet


async def test_long_pack_signature_under_many_marker_layers_peels():
    marks = _spaced_marks(6)
    lead = f"{marks} CLD: {marks}"
    trail = f"{marks} CLD {marks}"
    reply = f"{lead}\n\nthe plan is to ship on Friday\n\n{trail}\n"
    take, packet, _transcript = await _packet_for_gateway_reply(
        reply, identity_packs=["example_prefixes"],
    )
    assert take.status == TakeStatus.KEPT
    assert take.content == "the plan is to ship on Friday"
    assert "cld" not in packet.casefold()
    assert take.identity_redacted
    assert take.supervisor_only == reply
    assert reply not in packet


async def test_signature_that_leaves_nothing_fails_through_the_packet():
    marks = _spaced_marks(6)
    reply = f"{marks} Qwen {marks}\n"
    take, packet, transcript = await _packet_for_gateway_reply(reply)
    assert take.status == TakeStatus.FAILED
    assert take.content == "[ERROR] Expert 1: empty reply"
    assert take.identity_redacted
    assert take.supervisor_only == reply
    assert "qwen" not in packet.casefold()
    assert reply not in packet
    assert "empty reply" not in packet
    assert "identity redacted" in transcript
    assert reply.strip() in transcript
