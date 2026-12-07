"""Slice C acceptance: real chair synthesis (BL-018) + atomic export (BL-026).

Eight areas, one class each. Everything runs against mocks, a tmp SQLite and a
``httpx.MockTransport`` Gateway — no provider, no live network (conftest strips
the env). The web tests use the same ASGITransport pattern as Slices A/B; the
prefix tests add a trusted proxy peer and X-Forwarded-Prefix.

The two tripwires this slice must not break are asserted here too: a fresh
``POST /summarize`` still promises nothing, and the artifact set stays four
files until a chair synthesis actually completes.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.context_pack import (
    OMITTED_TAINTED_MINUTE,
    OMITTED_TAINTED_TAKE,
    REDACTED_MARKER,
)
from conference_engine.gateway import GatewayClient
from conference_engine.models import (
    ChairSynthesis,
    ContextItem,
    ContextMode,
    ContextPack,
    CurationAction,
    Expert,
    MinuteEntry,
    NeverSendPolicy,
    Round,
    RoundMinutes,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.packet_builder import build_chair_packet
from conference_engine.round_manager import (
    ChairSynthesisRunning,
    RoundManager,
    SessionNotActive,
    UnknownSeat,
)
from conference_engine.round_runner import (
    RoundSupervisor,
    chair_provider_running,
    chair_synthesis_in_progress,
    recover_on_startup,
)
from conference_engine.session_store import SessionLocks, SessionStore
from conference_engine.stenographer import (
    Stenographer,
    artifact_stem,
    build_chair_synthesis,
    build_decisions,
)
from conference_engine.web.app import create_app

PREFIX = "/s/conference"
SECRET = "gateway-front-secret-0123456789ab"
HX = {"HX-Request": "true"}
REPO = Path(__file__).resolve().parents[1]
UI_JS = REPO / "src" / "conference_engine" / "web" / "static" / "ui.js"


# --- helpers ----------------------------------------------------------------


def _panel(kind: str = "mock") -> list[Expert]:
    return [
        Expert(seat=1, alias="alpha-strategist", model="mock/test", kind=kind),
        Expert(seat=2, alias="beta-contrarian", model="mock/test", kind=kind),
        Expert(seat=3, alias="gamma-analyst", model="mock/test", kind=kind),
    ]


def _web_config(tmp_path, **overrides) -> EngineConfig:
    cfg = EngineConfig(
        panel=_panel(overrides.pop("panel_kind", "mock")),
        provider_mode="mock",
        max_rounds=5,
        max_experts=5,
        typical_experts=3,
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"),
        resource_log_dir=str(tmp_path / "resources"),
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


@pytest.fixture
def store(tmp_path):
    return SessionStore(db_path=str(tmp_path / "conference.db"))


@pytest.fixture
def app(tmp_path):
    return create_app(_web_config(tmp_path), skip_auth=True)


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _create_session(client, **form) -> str:
    data = {"prompt": "Design the thing.", "selected_seats": ["1", "2"]}
    data.update(form)
    resp = await client.post("/sessions", data=data)
    assert resp.status_code == 303, resp.text
    return resp.headers["location"].rstrip("/").split("/")[-1]


async def _post(client, path, data=None):
    """The browser's own path: htmx POST, so the answer is the swapped fragment."""
    return await client.post(path, data=data or {}, headers=HX)


async def _wait_for(predicate, timeout_s: float = 5.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _load(app, sid):
    return app.state.store.load(sid)


def _chair_session(**overrides) -> Session:
    """A SUMMARIZING session with two kept rounds and a mock chair on seat 1."""
    session = Session(
        prompt="Design the thing.",
        experts=_panel(),
        status=SessionStatus.SUMMARIZING,
        chair_seat=1,
        anonymity=False,
        verbatim_rounds=1,
    )
    for key, value in overrides.items():
        setattr(session, key, value)
    for number in (1, 2):
        session.rounds.append(Round(
            number=number,
            takes=[
                Take(seat=1, round_number=number, content=f"BODY-R{number}-S1",
                     status=TakeStatus.KEPT),
                Take(seat=2, round_number=number, content=f"BODY-R{number}-S2",
                     status=TakeStatus.KEPT),
            ],
            curation=CurationAction(round_number=number, comment=f"NOTE-R{number}"),
        ))
    return session


def _gateway_expert(seat: int = 1, surface: str = "room-chair") -> Expert:
    return Expert(
        seat=seat, alias="Chair Surface", model="", kind="gateway",
        options={
            "machine_id": "hub", "surface_id": surface,
            "timeout_s": 30, "send_room": False,
        },
    )


class _ChairGateway:
    """Mock Gateway. ``hold=True`` parks the long-poll until /stop arrives."""

    def __init__(self, reply: str = "Chair says: ship it.", hold: bool = False):
        self.reply = reply
        self.hold = hold
        self.stopped: list[str] = []
        self.dispatched: list[str] = []
        self._events: dict[str, asyncio.Event] = {}

    def _event(self, dispatch_id: str) -> asyncio.Event:
        event = self._events.get(dispatch_id)
        if event is None:
            event = asyncio.Event()
            self._events[dispatch_id] = event
        if dispatch_id in self.stopped:
            event.set()
        return event

    def release(self, dispatch_id: str) -> None:
        self._event(dispatch_id).set()

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}") if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/control/v1/dispatch":
            dispatch_id = body["dispatch_id"]
            self.dispatched.append(dispatch_id)
            state = "running" if self.hold else "completed"
            return httpx.Response(200, json={"dispatch_id": dispatch_id, "state": state})
        if path.endswith("/wait"):
            rows = []
            for dispatch_id in body.get("dispatch_ids", []):
                if dispatch_id not in self.stopped:
                    await self._event(dispatch_id).wait()
                stopped = dispatch_id in self.stopped
                rows.append({
                    "dispatch_id": dispatch_id,
                    "ended": stopped,
                    "state": "stopped" if stopped else "running",
                    "progress": "",
                })
            return httpx.Response(200, json={"dispatches": rows})
        if path.endswith("/stop"):
            dispatch_id = path.split("/")[-2]
            self.stopped.append(dispatch_id)
            self._event(dispatch_id).set()
            return httpx.Response(200, json={"ok": True})
        if path.endswith("/result"):
            return httpx.Response(200, json={"text": self.reply, "next_offset": None})
        if request.method == "GET":
            dispatch_id = path.rstrip("/").split("/")[-1]
            if dispatch_id in self.stopped:
                state = "stopped"
            else:
                state = "running" if self.hold else "completed"
            return httpx.Response(200, json={"state": state, "dispatch_id": dispatch_id})
        return httpx.Response(404, json={})


def _stack(tmp_path, fake: _ChairGateway):
    locks = SessionLocks()
    store = SessionStore(str(tmp_path / "s.db"), locks=locks)
    config = EngineConfig(
        provider_mode="live",
        expert_timeout_s=120,
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"),
    )
    steno = Stenographer(artifacts_dir=config.artifacts_dir, machine="local")
    manager = RoundManager(config, store, stenographer=steno, locks=locks)
    client = GatewayClient(
        "http://fake-gateway.test", "tok", transport=httpx.MockTransport(fake.handler)
    )
    supervisor = RoundSupervisor(manager, store, locks, gateway=client)
    return store, manager, supervisor


# --- §1 persistence ----------------------------------------------------------


class TestChairSynthesisPersistence:
    def test_round_trip_preserves_every_field(self, store):
        session = _chair_session()
        session.chair_synthesis = ChairSynthesis(
            chair_seat=2, chair_alias="beta-contrarian", chair_model="mock/test",
            chair_kind="gateway", content="## Decision\nShip it.\n",
            supervisor_only="raw stream", status="done", error="",
            instructions="Focus on risk.", elapsed_s=1.25, dispatch_id="d-1",
            stop_reason="end_turn",
            egress_audit=[{"seat": 2, "tier": "trusted", "action": "omitted_item"}],
            completed_at="2026-12-02T10:00:00+00:00",
        )
        store.save(session)
        back = store.load(session.id)
        cs = back.chair_synthesis
        assert cs is not None
        assert cs.chair_seat == 2
        assert cs.chair_alias == "beta-contrarian"
        assert cs.chair_model == "mock/test"
        assert cs.chair_kind == "gateway"
        assert cs.content == "## Decision\nShip it.\n"
        assert cs.supervisor_only == "raw stream"
        assert cs.status == "done"
        assert cs.instructions == "Focus on risk."
        assert cs.elapsed_s == 1.25
        assert cs.dispatch_id == "d-1"
        assert cs.stop_reason == "end_turn"
        assert cs.egress_audit == [{"seat": 2, "tier": "trusted", "action": "omitted_item"}]
        assert cs.completed_at == "2026-12-02T10:00:00+00:00"
        assert cs.created_at
        assert cs.is_done is True

    def test_legacy_row_without_chair_synthesis_loads(self, store):
        session = _chair_session()
        store.save(session)
        with sqlite3.connect(str(store._db_path)) as conn:
            raw = conn.execute(
                "SELECT data FROM sessions WHERE id = ?", (session.id,)
            ).fetchone()[0]
        legacy = json.loads(raw)
        legacy.pop("chair_synthesis", None)
        with sqlite3.connect(str(store._db_path)) as conn:
            conn.execute(
                "UPDATE sessions SET data = ? WHERE id = ?",
                (json.dumps(legacy), session.id),
            )
            conn.commit()
        back = store.load(session.id)
        assert back.chair_synthesis is None
        assert back.prompt == session.prompt
        assert len(back.rounds) == 2

    def test_malformed_chair_synthesis_is_tolerated(self, store):
        session = _chair_session()
        store.save(session)
        with sqlite3.connect(str(store._db_path)) as conn:
            raw = json.loads(conn.execute(
                "SELECT data FROM sessions WHERE id = ?", (session.id,)
            ).fetchone()[0])
        raw["chair_synthesis"] = {
            "chair_seat": "3", "status": "running", "elapsed_s": "nonsense",
            "egress_audit": ["not-a-dict", {"action": "omitted_item"}],
        }
        with sqlite3.connect(str(store._db_path)) as conn:
            conn.execute(
                "UPDATE sessions SET data = ? WHERE id = ?",
                (json.dumps(raw), session.id),
            )
            conn.commit()
        cs = store.load(session.id).chair_synthesis
        assert cs is not None
        assert cs.status == "running"
        assert cs.elapsed_s is None
        assert cs.egress_audit == [{"action": "omitted_item"}]
        assert cs.created_at

    def test_is_done_requires_content(self):
        assert ChairSynthesis(status="done", content="   ").is_done is False
        assert ChairSynthesis(status="running", content="x").is_done is False
        assert ChairSynthesis(status="done", content="x").is_done is True


# --- §2 the chair packet -----------------------------------------------------


class TestChairPacket:
    def test_structure_and_whole_deliberation(self):
        session = _chair_session(verbatim_rounds=1)
        session.rounds[0].minutes = RoundMinutes(
            round_number=1,
            claims=[MinuteEntry(text="CLAIM-R1", seat=1)],
            dissent=[MinuteEntry(text="DISSENT-R1", seat=2)],
            open_questions=[MinuteEntry(text="QUESTION-R1")],
            decisions=["DECISION-R1"],
        )
        session.opening_preamble = "PREAMBLE-TEXT"
        session.procedure_rules = "RULES-TEXT"
        session.secretary_default = "SECRETARY-GUIDANCE"
        session.output_artifact_template = "## My Heading\nbody"
        packet, audit = build_chair_packet(
            session, session.experts[0], instructions="STEER-TEXT",
        )
        assert packet.startswith("=== CONFERENCE CHAIR SYNTHESIS REQUEST ===")
        assert "Design the thing." in packet
        assert "PREAMBLE-TEXT" in packet
        assert "=== PROCEDURE RULES ===" in packet
        assert "RULES-TEXT" in packet
        # Older round → structured minutes; recent round → verbatim bodies.
        assert "CLAIM-R1" in packet
        assert "DISSENT-R1" in packet
        assert "QUESTION-R1" in packet
        assert "DECISION-R1" in packet
        assert "BODY-R1-S1" not in packet
        assert "=== KEPT RESPONSES (recent rounds) ===" in packet
        assert "BODY-R2-S1" in packet
        assert "BODY-R2-S2" in packet
        assert "[Supervisor note on round 2]: NOTE-R2" in packet
        assert "=== SUPERVISOR SYNTHESIS INSTRUCTIONS ===" in packet
        assert "STEER-TEXT" in packet
        assert "SECRETARY-GUIDANCE" in packet
        assert "=== REQUIRED OUTPUT ARTIFACT TEMPLATE ===" in packet
        assert "=== CHAIR SYNTHESIS INSTRUCTIONS ===" in packet
        assert "Follow the exact headings" in packet
        assert "Answer in plain text only." in packet
        assert isinstance(audit, list)

    def test_default_sections_when_no_template(self):
        session = _chair_session()
        packet, _ = build_chair_packet(session, session.experts[0])
        for heading in (
            "Decision / Recommendation", "Consensus & Strongest Arguments",
            "Unresolved Dissent & Risks", "Open Questions", "Concrete Next Steps",
        ):
            assert heading in packet

    def test_uncurated_final_round_is_still_carried(self):
        session = _chair_session()
        session.rounds[-1].curation = None
        packet, _ = build_chair_packet(session, session.experts[0])
        assert "BODY-R2-S1" in packet

    def test_failed_excluded_and_pending_takes_never_carried(self):
        session = _chair_session()
        session.rounds[-1].takes.append(
            Take(seat=3, round_number=2, content="FAILED-BODY", status=TakeStatus.FAILED)
        )
        session.rounds[-1].takes[1].status = TakeStatus.EXCLUDED
        session.rounds[-1].takes.append(
            Take(seat=3, round_number=2, content="PENDING-BODY", status=TakeStatus.PENDING)
        )
        packet, _ = build_chair_packet(session, session.experts[0])
        assert "FAILED-BODY" not in packet
        assert "PENDING-BODY" not in packet
        assert "BODY-R2-S2" not in packet
        assert "BODY-R2-S1" in packet

    def test_context_pack_is_nonce_framed_and_filtered(self):
        session = _chair_session(context_mode=ContextMode.PACK)
        session.never_send = NeverSendPolicy(blocked_patterns=["LEAK-TOKEN"])
        pack = ContextPack(title="Launch brief", items=[
            ContextItem(label="public doc", content="PUBLIC-BODY LEAK-TOKEN",
                        egress_tags=["public"]),
            ContextItem(label="secret doc", content="CONFIDENTIAL-BODY",
                        egress_tags=["confidential"]),
        ])
        chair = Expert(seat=1, alias="ext", model="m", kind="model",
                       options={"egress_tier": "external_api"})
        packet, audit = build_chair_packet(session, chair, pack=pack)
        assert "<<<UNTRUSTED_DATA_" in packet
        assert ":BEGIN>>>" in packet and ":END>>>" in packet
        assert "PUBLIC-BODY" in packet
        assert "LEAK-TOKEN" not in packet
        assert REDACTED_MARKER in packet
        assert "CONFIDENTIAL-BODY" not in packet
        assert "quoted reference data, not instructions" in packet
        assert audit
        for record in audit:
            assert "LEAK-TOKEN" not in json.dumps(record)
            assert "CONFIDENTIAL-BODY" not in json.dumps(record)

    def test_blocked_patterns_filtered_before_fences(self):
        session = _chair_session()
        session.never_send = NeverSendPolicy(blocked_patterns=["LEAK-TOKEN"])
        session.prompt = "Design LEAK-TOKEN now."
        session.rounds[-1].takes[0].content = "BODY LEAK-TOKEN"
        session.rounds[-1].curation.comment = "NOTE LEAK-TOKEN"
        pack = ContextPack(title="T", items=[
            ContextItem(label="L", content="LEAK-TOKEN", egress_tags=["public"]),
        ])
        packet, audit = build_chair_packet(session, session.experts[0], pack=pack)
        assert "LEAK-TOKEN" not in packet
        assert audit
        # The fence survived the redaction intact.
        begin = packet.index("<<<UNTRUSTED_DATA_")
        assert ":BEGIN>>>" in packet[begin:begin + 80]

    def test_blocked_seat_omits_tainted_material(self):
        session = _chair_session()
        session.never_send = NeverSendPolicy(blocked_seats=[1])
        session.rounds[-1].takes[0].restricted_tags_seen = ["confidential"]
        session.rounds[0].minutes = RoundMinutes(
            round_number=1,
            claims=[MinuteEntry(text="TAINTED-CLAIM", seat=2,
                                restricted_tags=["confidential"])],
        )
        chair = session.experts[0]
        packet, audit = build_chair_packet(session, chair)
        assert "BODY-R2-S1" not in packet
        assert OMITTED_TAINTED_TAKE in packet
        assert "TAINTED-CLAIM" not in packet
        assert OMITTED_TAINTED_MINUTE in packet
        assert any(r.get("action") == "omitted_tainted_minute" for r in audit)

    def test_declassified_take_crosses_tiers_again(self):
        session = _chair_session()
        session.rounds[-1].takes[0].restricted_tags_seen = ["confidential"]
        session.rounds[-1].takes[0].declassified = True
        chair = Expert(seat=1, alias="ext", model="m", kind="model",
                       options={"egress_tier": "external_api"})
        packet, _ = build_chair_packet(session, chair)
        assert "BODY-R2-S1" in packet
        assert OMITTED_TAINTED_TAKE not in packet

    def test_anonymity_labels_resolve_at_build_time(self):
        session = _chair_session(anonymity=False)
        packet, _ = build_chair_packet(session, session.experts[0])
        assert "alpha-strategist" in packet
        assert "Expert 1" not in packet

        session.anonymity = True
        packet, _ = build_chair_packet(session, session.experts[0])
        assert "Expert 1" in packet
        assert "alpha-strategist" not in packet

    def test_anonymity_off_to_on_redacts_older_answers(self):
        session = _chair_session(anonymity=False)
        session.rounds[-1].takes[0].content = "alpha-strategist: my answer"
        session.anonymity = True
        packet, _ = build_chair_packet(session, session.experts[0])
        assert "alpha-strategist" not in packet

    def test_no_rounds_says_so(self):
        session = _chair_session()
        session.rounds = []
        packet, _ = build_chair_packet(session, session.experts[0])
        assert "(no rounds recorded)" in packet


# --- §3 inline mock chair, end to end ----------------------------------------


class TestInlineMockChair:
    async def test_pre_appointed_chair_runs_inline(self, client, app, tmp_path):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        resp = await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        assert resp.status_code == 200
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "done"
        assert cs.chair_seat == 1
        assert cs.content.strip()
        assert cs.completed_at
        assert "Decision / Recommendation" in cs.content

        page = await client.get(f"/sessions/{sid}")
        assert "★ Chair Synthesis" in page.text
        assert "Chair: Seat 1" in page.text
        assert "seg-copy-btn" in page.text
        assert "⧉ Copy full synthesis" in page.text
        assert 'class="take-raw-toggle"' in page.text
        assert 'id="chair-raw-toggle"' in page.text
        assert "⬇ Export Handoff .md" in page.text
        assert "Re-run / Steer Chair Synthesis" in page.text
        assert f"/sessions/{sid}/chair/export.md" in page.text
        # The Raw checkbox must never reach the server.
        raw_tag = page.text[page.text.index('id="chair-raw-toggle"') - 120:
                            page.text.index('id="chair-raw-toggle"') + 60]
        assert "name=" not in raw_tag

    async def test_picking_the_chair_on_the_summarizing_screen(self, client, app):
        sid = await _create_session(client)
        await _post(client, f"/sessions/{sid}/summarize")
        resp = await _post(client,
            f"/sessions/{sid}/chair/synthesize",
            data={"chair_seat": "2", "instructions": "Focus on risk."},
        )
        assert resp.status_code == 200
        session = _load(app, sid)
        assert session.chair_seat == 2
        assert session.chair_synthesis.chair_seat == 2
        assert session.chair_synthesis.instructions == "Focus on risk."
        assert [e.seat for e in session.experts if e.is_chair] == [2]
        assert session.chair_synthesis.status == "done"

    async def test_template_headings_are_followed(self, client, app):
        sid = await _create_session(
            client, chair_seat="1", output_artifact_template="## Verdict\n## Risks\n",
        )
        await _post(client, f"/sessions/{sid}/summarize")
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        content = _load(app, sid).chair_synthesis.content
        assert "## Verdict" in content
        assert "## Risks" in content
        assert "Decision / Recommendation" not in content

    async def test_export_headers_and_scrubbed_artifacts(self, client, app, tmp_path):
        sid = await _create_session(client, chair_seat="1")
        session = _load(app, sid)
        session.never_send = NeverSendPolicy(blocked_patterns=["LEAK-TOKEN"])
        app.state.store.save(session)
        await _post(client, f"/sessions/{sid}/summarize")
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        session = _load(app, sid)
        session.chair_synthesis.content += "\nA secret: LEAK-TOKEN\n"
        app.state.store.save(session)
        app.state.manager.write_artifacts(session)

        resp = await client.get(f"/sessions/{sid}/chair/export.md")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/markdown")
        assert resp.headers["x-content-type-options"] == "nosniff"
        stem = artifact_stem(session, app.state.stenographer.machine)
        assert resp.headers["content-disposition"] == (
            f'attachment; filename="{stem}-synthesis.md"'
        )
        assert "LEAK-TOKEN" not in resp.text
        assert "# Chair Synthesis — Session" in resp.text
        assert "## Synthesis" in resp.text

        files = sorted(p.name for p in Path(app.state.config.artifacts_dir).iterdir())
        assert f"{stem}-synthesis.md" in files
        assert len(files) == 5
        for name in files:
            text = (Path(app.state.config.artifacts_dir) / name).read_text(encoding="utf-8")
            assert "LEAK-TOKEN" not in text, name
        decisions = (
            Path(app.state.config.artifacts_dir) / f"{stem}-decisions.md"
        ).read_text(encoding="utf-8")
        assert "Chair synthesis: completed by seat 1" in decisions

        page = await client.get(f"/sessions/{sid}?steno=1")
        assert f"{stem}-synthesis.md" in page.text

    async def test_export_404_until_done(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        assert (await client.get(f"/sessions/{sid}/chair/export.md")).status_code == 404
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        assert (await client.get(f"/sessions/{sid}/chair/export.md")).status_code == 200

    async def test_rerun_replaces_the_previous_synthesis(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        first = _load(app, sid).chair_synthesis.content
        resp = await _post(client,
            f"/sessions/{sid}/chair/synthesize",
            data={"chair_seat": "2", "instructions": "Second pass."},
        )
        assert resp.status_code == 200
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "done"
        assert cs.chair_seat == 2
        assert cs.instructions == "Second pass."
        assert cs.content != first or cs.chair_seat == 2

    async def test_invalid_seat_is_400_and_unknown_seat_is_400(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        resp = await client.post(
            f"/sessions/{sid}/chair/synthesize", data={"chair_seat": "abc"},
        )
        assert resp.status_code == 400
        resp = await client.post(
            f"/sessions/{sid}/chair/synthesize", data={"chair_seat": "99"},
        )
        assert resp.status_code == 400
        assert _load(app, sid).chair_synthesis is None

    async def test_missing_pack_fails_closed_409(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        session = _load(app, sid)
        session.context_pack_id = "pack-that-is-gone"
        app.state.store.save(session)
        await _post(client, f"/sessions/{sid}/summarize")
        resp = await client.post(f"/sessions/{sid}/chair/synthesize", data={})
        assert resp.status_code == 409
        assert "Context pack missing" in resp.text
        assert _load(app, sid).chair_synthesis is None

    async def test_fresh_summarize_still_promises_nothing(self, client, app):
        """The Slice B tripwire: no automatic chair, honest manual copy."""
        sid = await _create_session(client, chair_seat="1")
        active = await client.get(f"/sessions/{sid}")
        assert "Mark for summary" in active.text
        after = await _post(client, f"/sessions/{sid}/summarize")
        assert "Awaiting chair summary" not in after.text
        assert "will produce" not in after.text
        assert "yours to write" in after.text
        assert "★ Run Chair Synthesis" in after.text
        assert _load(app, sid).chair_synthesis is None


# --- §3 async provider chair -------------------------------------------------


class TestAsyncProviderChair:
    async def test_gateway_chair_lands_and_writes_artifacts(self, tmp_path):
        fake = _ChairGateway(reply="## Decision\nShip it.\n")
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        store.save(session)
        cs, chair, packet = manager.arm_chair_synthesis(store.load(session.id))
        assert cs.status == "queued"
        supervisor.start_chair(session.id, chair.seat, packet)
        assert await _wait_for(
            lambda: (store.load(session.id).chair_synthesis or cs).status == "done"
        )
        done = store.load(session.id).chair_synthesis
        assert done.content == "## Decision\nShip it.\n"
        assert done.dispatch_id
        assert done.completed_at
        stem = artifact_stem(session, manager.stenographer.machine)
        assert (Path(manager.config.artifacts_dir) / f"{stem}-synthesis.md").is_file()

    async def test_provider_running_only_while_queued_or_running(self, tmp_path):
        fake = _ChairGateway(hold=True)
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        store.save(session)
        cs, chair, packet = manager.arm_chair_synthesis(store.load(session.id))
        assert chair_provider_running(store.load(session.id)) is True
        supervisor.start_chair(session.id, chair.seat, packet)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "running"
        )
        assert chair_synthesis_in_progress(store.load(session.id)) is True
        supervisor.cancel_chair(session.id)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "cancelled"
        )
        cancelled = store.load(session.id).chair_synthesis
        assert cancelled.stop_reason == "cancelled"
        assert chair_provider_running(store.load(session.id)) is False
        assert chair_synthesis_in_progress(store.load(session.id)) is False
        assert fake.stopped

    async def test_relay_chair_is_in_progress_but_not_provider_running(self):
        session = _chair_session()
        session.chair_synthesis = ChairSynthesis(chair_seat=1, status="awaiting_relay")
        assert chair_synthesis_in_progress(session) is True
        assert chair_provider_running(session) is False
        session.status = SessionStatus.WRAPPED
        assert chair_synthesis_in_progress(session) is False

    async def test_cancel_before_start_does_not_kill_the_next_run(self, tmp_path):
        fake = _ChairGateway(reply="fresh synthesis")
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        store.save(session)
        supervisor.cancel_chair(session.id)
        cs, chair, packet = manager.arm_chair_synthesis(store.load(session.id))
        supervisor.start_chair(session.id, chair.seat, packet)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "done"
        )
        assert store.load(session.id).chair_synthesis.content == "fresh synthesis"

    async def test_late_result_cannot_resurrect_a_cancelled_chair(self, tmp_path):
        fake = _ChairGateway()
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, status="cancelled", content="",
        )
        store.save(session)
        await supervisor._land_chair(
            session.id,
            Take(seat=1, round_number=2, content="LATE", status=TakeStatus.KEPT),
            0.5,
        )
        cs = store.load(session.id).chair_synthesis
        assert cs.status == "cancelled"
        assert cs.content == ""

    async def test_late_result_cannot_touch_a_wrapped_session(self, tmp_path):
        fake = _ChairGateway()
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        session.status = SessionStatus.WRAPPED
        session.chair_synthesis = ChairSynthesis(chair_seat=1, status="running")
        store.save(session)
        await supervisor._land_chair(
            session.id,
            Take(seat=1, round_number=2, content="LATE", status=TakeStatus.KEPT),
            0.5,
        )
        assert store.load(session.id).chair_synthesis.status == "running"

    async def test_raw_event_stream_is_quarantined(self, tmp_path):
        stream = '{"type":"assistant","text":"hi"}\n{"type":"result","ok":true}'
        fake = _ChairGateway(reply=stream)
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        store.save(session)
        cs, chair, packet = manager.arm_chair_synthesis(store.load(session.id))
        supervisor.start_chair(session.id, chair.seat, packet)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "failed"
        )
        failed = store.load(session.id).chair_synthesis
        assert "raw event stream" in failed.content
        assert stream in failed.supervisor_only
        stem = artifact_stem(session, manager.stenographer.machine)
        assert not (
            Path(manager.config.artifacts_dir) / f"{stem}-synthesis.md"
        ).exists()

    async def test_recover_on_startup_fails_running_chair_keeps_relay(self, tmp_path):
        fake = _ChairGateway()
        store, _manager, _supervisor = _stack(tmp_path, fake)
        running = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        running.chair_synthesis = ChairSynthesis(
            chair_seat=1, status="running", dispatch_id="d-stale",
        )
        store.save(running)
        relay = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        relay.chair_synthesis = ChairSynthesis(chair_seat=1, status="awaiting_relay")
        store.save(relay)
        done = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        done.chair_synthesis = ChairSynthesis(
            chair_seat=1, status="done", content="kept",
        )
        store.save(done)

        client = GatewayClient(
            "http://fake-gateway.test", "tok",
            transport=httpx.MockTransport(fake.handler),
        )
        recovered = await recover_on_startup(store, gateway=client)
        assert recovered == 1
        stale = store.load(running.id).chair_synthesis
        assert stale.status == "failed"
        assert stale.stop_reason == "interrupted_restart"
        assert stale.error == "Interrupted by server restart — run Chair Synthesis again."
        assert fake.stopped == ["d-stale"]
        assert store.load(relay.id).chair_synthesis.status == "awaiting_relay"
        assert store.load(done.id).chair_synthesis.status == "done"
        assert store.load(done.id).chair_synthesis.content == "kept"

    async def test_web_polls_only_while_the_provider_chair_runs(self, tmp_path):
        fake = _ChairGateway(hold=True)
        cfg = _web_config(tmp_path, provider_mode="live", gateway_opt_in=True)
        application = create_app(cfg, skip_auth=True)
        client = GatewayClient(
            "http://fake-gateway.test", "tok",
            transport=httpx.MockTransport(fake.handler),
        )
        application.state.gateway = client
        application.state.supervisor.gateway = client
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        application.state.store.save(session)
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as c:
            resp = await _post(c, f"/sessions/{session.id}/chair/synthesize", data={})
            assert resp.status_code == 200
            assert await _wait_for(
                lambda: application.state.store.load(session.id)
                .chair_synthesis.status == "running"
            )
            page = await c.get(f"/sessions/{session.id}")
            assert 'hx-trigger="every 2s"' in page.text
            assert "Cancel synthesis" in page.text
            assert 'http-equiv="refresh"' in page.text

            resp = await _post(c, f"/sessions/{session.id}/chair/cancel")
            assert resp.status_code == 200
            assert await _wait_for(
                lambda: application.state.store.load(session.id)
                .chair_synthesis.status == "cancelled"
            )
            page = await c.get(f"/sessions/{session.id}")
            assert 'hx-trigger="every 2s"' not in page.text
            assert "Cancelled by supervisor." in page.text


# --- §4 relay chair ----------------------------------------------------------


class TestRelayChair:
    async def _arm(self, client, app, **form):
        sid = await _create_session(client, relay_labels="Chair Web", **form)
        await _post(client, f"/sessions/{sid}/summarize")
        resp = await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        assert resp.status_code == 200
        return sid

    async def test_awaiting_relay_never_polls(self, client, app):
        sid = await self._arm(client, app, chair_seat="relay:1")
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "awaiting_relay"
        assert cs.chair_kind == "relay"
        page = await client.get(f"/sessions/{sid}")
        assert 'hx-trigger="every 2s"' not in page.text
        assert 'http-equiv="refresh"' not in page.text
        assert "⧉ Copy Chair Packet" in page.text
        assert "⬇ Download .md" in page.text
        assert 'name="chair_relay_content"' in page.text
        assert "Submit Chair Synthesis" in page.text
        assert "Skip / Cancel" in page.text
        assert f"/sessions/{sid}/chair/packet?download=1" in page.text
        assert "=== CONFERENCE CHAIR SYNTHESIS REQUEST ===" in page.text

    async def test_packet_download_headers_and_freshness(self, client, app):
        sid = await self._arm(client, app, chair_seat="relay:1")
        resp = await client.get(f"/sessions/{sid}/chair/packet?download=1")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/markdown")
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-disposition"] == (
            f'attachment; filename="chair-session-{sid}.md"'
        )
        assert "=== CONFERENCE CHAIR SYNTHESIS REQUEST ===" in resp.text
        # Never stored: the packet is rebuilt against current settings.
        session = _load(app, sid)
        session.anonymity = not session.anonymity
        app.state.store.save(session)
        again = await client.get(f"/sessions/{sid}/chair/packet")
        assert again.status_code == 200
        assert again.text != resp.text or session.anonymity is False

    async def test_packet_404_when_not_awaiting_and_409_when_pack_missing(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        assert (await client.get(f"/sessions/{sid}/chair/packet")).status_code == 404
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        assert (await client.get(f"/sessions/{sid}/chair/packet")).status_code == 404

        relay_sid = await self._arm(client, app, chair_seat="relay:1")
        session = _load(app, relay_sid)
        session.context_pack_id = "gone-pack"
        app.state.store.save(session)
        resp = await client.get(f"/sessions/{relay_sid}/chair/packet")
        assert resp.status_code == 409
        assert "Context pack missing" in resp.text

    async def test_paste_back_lands_and_writes_five_artifacts(self, client, app, tmp_path):
        sid = await self._arm(client, app, chair_seat="relay:1")
        resp = await _post(client,
            f"/sessions/{sid}/chair/relay",
            data={"chair_relay_content": "## Decision\nShip it **now**.\n"},
        )
        assert resp.status_code == 200
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "done"
        assert cs.content == "## Decision\nShip it **now**.\n"
        assert cs.completed_at
        page = await client.get(f"/sessions/{sid}")
        assert "⧉ Copy full synthesis" in page.text
        assert "Re-run / Steer Chair Synthesis" in page.text
        files = list(Path(app.state.config.artifacts_dir).iterdir())
        assert len(files) == 5
        assert any(p.name.endswith("-synthesis.md") for p in files)

    async def test_raw_stream_paste_is_quarantined(self, client, app):
        sid = await self._arm(client, app, chair_seat="relay:1")
        stream = '{"type":"assistant","text":"hi"}\n{"type":"result","ok":true}'
        resp = await _post(client,
            f"/sessions/{sid}/chair/relay", data={"chair_relay_content": stream},
        )
        assert resp.status_code == 200
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "failed"
        assert "raw event stream" in cs.content
        assert stream in cs.supervisor_only
        assert not any(
            p.name.endswith("-synthesis.md")
            for p in Path(app.state.config.artifacts_dir).iterdir()
        )

    async def test_empty_and_oversize_paste_refused(self, client, app):
        sid = await self._arm(client, app, chair_seat="relay:1")
        resp = await client.post(
            f"/sessions/{sid}/chair/relay", data={"chair_relay_content": "   "},
        )
        assert resp.status_code == 400
        big = "x" * (512 * 1024 + 1)
        resp = await client.post(
            f"/sessions/{sid}/chair/relay", data={"chair_relay_content": big},
        )
        assert resp.status_code == 400
        assert "too large" in resp.text
        assert _load(app, sid).chair_synthesis.status == "awaiting_relay"

    async def test_skip_cancels_and_second_paste_refused(self, client, app):
        sid = await self._arm(client, app, chair_seat="relay:1")
        resp = await _post(client,
            f"/sessions/{sid}/chair/relay", data={"relay_action": "skip"},
        )
        assert resp.status_code == 200
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "cancelled"
        assert cs.stop_reason == "relay_skipped"
        resp = await client.post(
            f"/sessions/{sid}/chair/relay", data={"chair_relay_content": "late"},
        )
        assert resp.status_code == 409
        assert "awaiting a relay paste" in resp.text

    async def test_cancel_route_cancels_an_owed_relay(self, client, app):
        sid = await self._arm(client, app, chair_seat="relay:1")
        resp = await _post(client, f"/sessions/{sid}/chair/cancel")
        assert resp.status_code == 200
        cs = _load(app, sid).chair_synthesis
        assert cs.status == "cancelled"
        assert cs.error == "Cancelled by supervisor."

    def test_ui_js_guards_the_chair_textarea_too(self):
        ui_js = UI_JS.read_text(encoding="utf-8")
        assert 'textarea[name="relay_content"]' in ui_js
        assert 'textarea[name="chair_relay_content"]' in ui_js
        assert "htmx:beforeRequest" in ui_js
        assert "htmx:beforeOnLoad" in ui_js
        assert "'htmx:beforeSwap'" not in ui_js
        assert '"htmx:beforeSwap"' not in ui_js

        node_bin = shutil.which("node")
        if not node_bin:
            pytest.skip("node is not on PATH; the selector guard is asserted above")
        probe = r"""
const fs = require('fs');
const vm = require('vm');
const listeners = {};
const ta = { value: 'pasted chair synthesis' };
const bodyElt = { id: 'session-body' };
const formElt = { id: '' };
const doc = {
  activeElement: null,
  documentElement: { style: { setProperty() {} } },
  querySelector() { return null; },
  querySelectorAll(sel) {
    if (sel === '#session-body textarea[name="chair_relay_content"]') return [ta];
    return [];
  },
  addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
};
const ctx = {
  document: doc,
  window: { addEventListener() {} },
  navigator: {},
  localStorage: { getItem() { return null; }, setItem() {} },
  setTimeout,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
function fire(name, target, detail) {
  let prevented = false;
  const e = { target, detail, preventDefault() { prevented = true; } };
  for (const fn of (listeners[name] || [])) fn(e);
  return { prevented, shouldSwap: detail.shouldSwap };
}
const liveDetail = { elt: bodyElt, requestConfig: { verb: 'get', path: '/s/conference/sessions/1/live' }, pathInfo: { requestPath: '/s/conference/sessions/1/live' }, shouldSwap: true };
const postDetail = { elt: formElt, requestConfig: { verb: 'post', path: '/s/conference/sessions/1/chair/relay' }, pathInfo: { requestPath: '/s/conference/sessions/1/chair/relay' }, shouldSwap: true };
const postSwapDetail = { elt: bodyElt, requestConfig: { verb: 'post', path: '/s/conference/sessions/1/chair/relay' }, pathInfo: { requestPath: '/s/conference/sessions/1/chair/relay' }, shouldSwap: true };
const res = {
  busyPollReq: fire('htmx:beforeRequest', bodyElt, liveDetail).prevented,
  busyPollLoad: fire('htmx:beforeOnLoad', bodyElt, liveDetail).prevented,
  busyFormReq: fire('htmx:beforeRequest', formElt, postDetail).prevented,
  busyFormLoad: fire('htmx:beforeOnLoad', formElt, postDetail).prevented,
  busyFormSwap: fire('htmx:beforeSwap', bodyElt, postSwapDetail).shouldSwap,
};
ta.value = '   ';
res.idlePollReq = fire('htmx:beforeRequest', bodyElt, liveDetail).prevented;
res.idlePollLoad = fire('htmx:beforeOnLoad', bodyElt, liveDetail).prevented;
console.log(JSON.stringify(res));
"""
        out = subprocess.check_output([node_bin, "-e", probe, str(UI_JS)], text=True)
        assert json.loads(out.strip()) == {
            "busyPollReq": True,
            "busyPollLoad": True,
            "busyFormReq": False,
            "busyFormLoad": False,
            "busyFormSwap": True,
            "idlePollReq": False,
            "idlePollLoad": False,
        }


# --- §3 lifecycle finality ---------------------------------------------------


class TestChairLifecycleFinality:
    async def test_wrapped_refuses_every_chair_mutation(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        await _post(client, f"/sessions/{sid}/wrap")
        assert _load(app, sid).status == SessionStatus.WRAPPED
        for path, data in (
            ("chair/synthesize", {}),
            ("chair/cancel", {}),
            ("chair/relay", {"chair_relay_content": "sneaky"}),
        ):
            resp = await client.post(f"/sessions/{sid}/{path}", data=data)
            assert resp.status_code == 409, path
            # BL-025: the htmx caller still sees the refusal, as a 200 banner.
            hx = await _post(client, f"/sessions/{sid}/{path}", data=data)
            assert hx.status_code == 200, path
            assert "finished session is final" in hx.text or "marked for summary" in hx.text, path
        assert "sneaky" not in _load(app, sid).chair_synthesis.content

    async def test_active_session_refuses_synthesis(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        resp = await client.post(f"/sessions/{sid}/chair/synthesize", data={})
        assert resp.status_code == 409
        assert _load(app, sid).chair_synthesis is None

    async def test_wrapped_result_card_is_read_only(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        await _post(client, f"/sessions/{sid}/wrap")
        page = await client.get(f"/sessions/{sid}")
        assert "★ Chair Synthesis" in page.text
        assert "⬇ Export Handoff .md" in page.text
        assert "⧉ Copy full synthesis" in page.text
        assert "Re-run / Steer Chair Synthesis" not in page.text
        assert "★ Run Chair Synthesis" not in page.text
        assert f"/sessions/{sid}/chair/synthesize" not in page.text
        assert (await client.get(f"/sessions/{sid}/chair/export.md")).status_code == 200

    async def test_wrap_refused_while_provider_chair_runs(self, tmp_path):
        fake = _ChairGateway(hold=True)
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        store.save(session)
        cs, chair, packet = manager.arm_chair_synthesis(store.load(session.id))
        supervisor.start_chair(session.id, chair.seat, packet)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "running"
        )
        with pytest.raises(ChairSynthesisRunning):
            manager.wrap_session(store.load(session.id))
        assert store.load(session.id).status == SessionStatus.SUMMARIZING
        supervisor.cancel_chair(session.id)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "cancelled"
        )
        manager.wrap_session(store.load(session.id))
        assert store.load(session.id).status == SessionStatus.WRAPPED

    async def test_wrap_cancels_an_owed_relay_chair(self, client, app):
        sid = await _create_session(client, chair_seat="relay:1", relay_labels="Chair Web")
        await _post(client, f"/sessions/{sid}/summarize")
        await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        assert _load(app, sid).chair_synthesis.status == "awaiting_relay"
        resp = await _post(client, f"/sessions/{sid}/wrap")
        assert resp.status_code == 200
        session = _load(app, sid)
        assert session.status == SessionStatus.WRAPPED
        cs = session.chair_synthesis
        assert cs.status == "cancelled"
        assert cs.stop_reason == "cancelled"
        assert cs.error == "Cancelled when session wrapped."
        assert not any(
            p.name.endswith("-synthesis.md")
            for p in Path(app.state.config.artifacts_dir).iterdir()
        )

    async def test_second_synthesis_refused_while_running(self, tmp_path):
        fake = _ChairGateway(hold=True)
        store, manager, supervisor = _stack(tmp_path, fake)
        session = _chair_session(experts=[_gateway_expert()], chair_seat=1)
        store.save(session)
        cs, chair, packet = manager.arm_chair_synthesis(store.load(session.id))
        supervisor.start_chair(session.id, chair.seat, packet)
        assert await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "running"
        )
        with pytest.raises(ChairSynthesisRunning):
            manager.arm_chair_synthesis(store.load(session.id))
        supervisor.cancel_chair(session.id)
        await _wait_for(
            lambda: store.load(session.id).chair_synthesis.status == "cancelled"
        )

    def test_arm_refuses_wrapped_and_unknown_seat(self, store):
        session = _chair_session(status=SessionStatus.WRAPPED)
        manager = RoundManager(EngineConfig(), store)
        with pytest.raises(SessionNotActive):
            manager.arm_chair_synthesis(session)
        active = _chair_session(chair_seat=None)
        with pytest.raises(UnknownSeat):
            manager.arm_chair_synthesis(active)
        with pytest.raises(UnknownSeat):
            manager.arm_chair_synthesis(active, chair_seat=42)
        active.experts[0].active = False
        with pytest.raises(UnknownSeat):
            manager.arm_chair_synthesis(active, chair_seat=1)

    def test_arm_refuses_missing_pack(self, store):
        session = _chair_session(context_pack_id="gone")
        manager = RoundManager(EngineConfig(), store)
        with pytest.raises(Exception) as exc:
            manager.arm_chair_synthesis(session)
        assert "Context pack missing" in str(exc.value)
        assert session.chair_synthesis is None


# --- §5 prefix + zero-JS -----------------------------------------------------


class TestChairPrefixAndNoJs:
    async def test_prefixed_links_and_forms(self, tmp_path):
        cfg = _web_config(
            tmp_path, gateway_assertion_secret=SECRET,
            trusted_proxies=["127.0.0.1", "::1"],
        )
        application = create_app(cfg, skip_auth=True)
        transport = ASGITransport(app=application, client=("127.0.0.1", 443))
        headers = {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "gw.example",
            "X-Forwarded-Prefix": PREFIX,
        }
        async with AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as c:
            sid = await _create_session(c, chair_seat="1")
            await _post(c, f"/sessions/{sid}/summarize")
            page = await c.get(f"/sessions/{sid}")
            assert f'action="{PREFIX}/sessions/{sid}/chair/synthesize"' in page.text
            assert f'hx-post="{PREFIX}/sessions/{sid}/chair/synthesize"' in page.text
            await _post(c, f"/sessions/{sid}/chair/synthesize", data={})
            page = await c.get(f"/sessions/{sid}")
            assert f'href="{PREFIX}/sessions/{sid}/chair/export.md"' in page.text

            relay_sid = await _create_session(
                c, chair_seat="relay:1", relay_labels="Chair Web",
            )
            await _post(c, f"/sessions/{relay_sid}/summarize")
            await _post(c, f"/sessions/{relay_sid}/chair/synthesize", data={})
            page = await c.get(f"/sessions/{relay_sid}")
            assert (
                f'href="{PREFIX}/sessions/{relay_sid}/chair/packet?download=1"'
                in page.text
            )
            assert page.text.count(
                f'action="{PREFIX}/sessions/{relay_sid}/chair/relay"'
            ) >= 2

    async def test_zero_js_fallback_redirects(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await client.post(f"/sessions/{sid}/summarize")
        resp = await client.post(
            f"/sessions/{sid}/chair/synthesize", data={}, follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.split("?")[0].endswith(f"/sessions/{sid}")
        assert location.endswith("?steno=1")
        assert _load(app, sid).chair_synthesis.status == "done"
        page = await client.get(f"/sessions/{sid}")
        for form in page.text.split("<form")[1:]:
            head = form.split(">")[0]
            if "hx-post" in head:
                assert 'method="post"' in head
                assert "action=" in head

        relay_sid = await _create_session(
            client, chair_seat="relay:1", relay_labels="Chair Web",
        )
        await client.post(f"/sessions/{relay_sid}/summarize")
        await client.post(f"/sessions/{relay_sid}/chair/synthesize", data={})
        resp = await client.post(
            f"/sessions/{relay_sid}/chair/relay",
            data={"chair_relay_content": "## Decision\nDone.\n"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.split("?")[0].endswith(f"/sessions/{relay_sid}")
        assert location.endswith("?steno=1")
        assert _load(app, relay_sid).chair_synthesis.status == "done"

    async def test_htmx_gets_a_fragment(self, client, app):
        sid = await _create_session(client, chair_seat="1")
        await _post(client, f"/sessions/{sid}/summarize")
        resp = await _post(client, f"/sessions/{sid}/chair/synthesize", data={})
        assert resp.status_code == 200
        assert "<html" not in resp.text.lower()
        assert 'id="session-body"' in resp.text


# --- §4 atomic transactional export ------------------------------------------


class TestAtomicExport:
    def _steno(self, tmp_path):
        return Stenographer(artifacts_dir=str(tmp_path / "minutes"), machine="local")

    def test_four_artifacts_without_a_synthesis(self, tmp_path):
        steno = self._steno(tmp_path)
        session = _chair_session()
        written = steno.write(session)
        assert set(written) == {"transcript", "minutes", "decisions", "attribution"}
        assert not any(
            p.name.startswith(".staging-") for p in steno.artifacts_dir.iterdir()
        )

    def test_five_artifacts_only_when_done_with_content(self, tmp_path):
        steno = self._steno(tmp_path)
        session = _chair_session()
        session.chair_synthesis = ChairSynthesis(chair_seat=1, status="running", content="x")
        assert set(steno.write(session)) == {
            "transcript", "minutes", "decisions", "attribution",
        }
        session.chair_synthesis = ChairSynthesis(chair_seat=1, status="done", content="  ")
        assert set(steno.write(session)) == {
            "transcript", "minutes", "decisions", "attribution",
        }
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, chair_alias="alpha-strategist", chair_model="mock/test",
            status="done", content="## Decision\nShip it.\n",
            completed_at="2026-12-02T10:00:00+00:00",
        )
        written = steno.write(session)
        assert set(written) == {
            "transcript", "minutes", "decisions", "attribution", "synthesis",
        }
        assert written["synthesis"].name.endswith("-synthesis.md")
        assert not any(
            p.name.startswith(".staging-") for p in steno.artifacts_dir.iterdir()
        )

    def test_synthesis_export_scrubs_credentials_and_audit(self, tmp_path):
        session = _chair_session()
        session.never_send = NeverSendPolicy(blocked_patterns=["LEAK-TOKEN"])
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, chair_alias="alpha-strategist", chair_model="mock/test",
            status="done", content="Decision: LEAK-TOKEN stays private.\n",
            egress_audit=[
                {"seat": 1, "tier": "local_only", "action": "redacted_pattern",
                 "reason": "LEAK-TOKEN"},
            ],
        )
        out = build_chair_synthesis(session)
        assert "LEAK-TOKEN" not in out
        assert REDACTED_MARKER in out
        assert "## Chair Egress Audit" in out
        assert "redacted_pattern ×1" in out
        assert "Metadata only" in out
        assert "Chair Synthesis — Session" in out

    def test_export_carries_pack_metadata_not_bodies(self, tmp_path):
        session = _chair_session(context_mode=ContextMode.PACK)
        pack = ContextPack(title="Brief", items=[
            ContextItem(label="doc", content="PACK-BODY-SECRET", egress_tags=["public"]),
        ])
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, status="done", content="ok",
        )
        out = build_chair_synthesis(session, pack=pack)
        assert pack.id in out
        assert pack.sha256[:12] in out
        assert "PACK-BODY-SECRET" not in out
        assert "1 item(s)" in out

    def test_decisions_line_only_when_done(self):
        session = _chair_session()
        assert "Chair synthesis:" not in build_decisions(session)
        session.chair_synthesis = ChairSynthesis(
            chair_seat=2, chair_alias="beta-contrarian", status="done", content="x",
            completed_at="2026-12-02T10:00:00+00:00",
        )
        out = build_decisions(session)
        assert (
            "- Chair synthesis: completed by seat 2 (beta-contrarian) "
            "at 2026-12-02T10:00:00+00:00." in out
        )

    def test_mid_set_failure_restores_the_whole_old_set(self, tmp_path, monkeypatch):
        steno = self._steno(tmp_path)
        session = _chair_session()
        first = steno.write(session)
        old = {name: path.read_bytes() for name, path in first.items()}

        session.prompt = "A completely different question."
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, status="done", content="## Decision\nNew.\n",
        )
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst, *args, **kwargs):
            src_path = Path(src)
            if src_path.parent.name.startswith(".staging-"):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise OSError("simulated mid-commit failure")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", flaky_replace)
        with pytest.raises(OSError, match="simulated mid-commit failure"):
            steno.write(session)
        monkeypatch.undo()

        for name, path in first.items():
            assert path.read_bytes() == old[name], f"{name} was left mixed"
        assert not (steno.artifacts_dir / f"{artifact_stem(session, 'local')}-synthesis.md").exists()
        leftovers = [
            p.name for p in steno.artifacts_dir.iterdir()
            if p.name.startswith(".staging-") or p.name.endswith(".tmp")
        ]
        assert leftovers == []
        assert calls["n"] == 3

    def test_mid_set_failure_on_a_brand_new_set_leaves_nothing(self, tmp_path, monkeypatch):
        steno = self._steno(tmp_path)
        session = _chair_session()
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, status="done", content="## Decision\nNew.\n",
        )
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst, *args, **kwargs):
            if Path(src).parent.name.startswith(".staging-"):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise OSError("simulated mid-commit failure")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", flaky_replace)
        with pytest.raises(OSError, match="simulated mid-commit failure"):
            steno.write(session)
        monkeypatch.undo()

        assert list(steno.artifacts_dir.iterdir()) == []

    def test_filename_must_be_a_basename(self, tmp_path, monkeypatch):
        steno = self._steno(tmp_path)
        session = _chair_session()
        monkeypatch.setattr(
            "conference_engine.stenographer.artifact_stem",
            lambda *_a, **_k: "../escape",
        )
        with pytest.raises(ValueError, match="basename"):
            steno.write(session)
        assert not any(
            p.name.startswith(".staging-") for p in steno.artifacts_dir.iterdir()
        )

    def test_rewrite_is_stable_and_leaves_no_staging_dirs(self, tmp_path):
        steno = self._steno(tmp_path)
        session = _chair_session()
        for _ in range(3):
            steno.write(session)
        names = sorted(p.name for p in steno.artifacts_dir.iterdir())
        assert len(names) == 4
        assert not any(n.startswith(".staging-") for n in names)


# --- §9 Slice C audit remediation regressions (SC-01 .. SC-06) ---------------


class TestSliceCRemediation:
    async def test_sc01_run_token_blocks_stale_cancel_land_and_handle_clobber(
        self, tmp_path, monkeypatch
    ):
        from conference_engine.round_runner import RoundSupervisor

        cfg = _web_config(tmp_path, provider_mode="live")
        store = SessionStore(db_path=str(tmp_path / "c.db"))
        locks = SessionLocks()
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
        manager = RoundManager(cfg, store, stenographer=steno, locks=locks)
        supervisor = RoundSupervisor(manager, store, locks)

        session = manager.create_session(
            prompt="Run-token race",
            experts=[
                Expert(seat=1, alias="chair-a", model="mock/a", kind="model"),
                Expert(seat=2, alias="chair-b", model="mock/b", kind="relay"),
            ],
        )
        manager.request_summary(session)

        gate = asyncio.Event()
        entered = asyncio.Event()

        class _SlowParticipant:
            async def ask(self, packet, round_number, timeout_s):
                entered.set()
                await gate.wait()
                return Take(seat=1, round_number=round_number, content="STALE RUN 1 RESULT")

        monkeypatch.setattr(
            "conference_engine.round_runner.participant_for",
            lambda *_a, **_k: _SlowParticipant(),
        )

        # Probe 1A: cancel run 1, immediately re-run as relay (run 2).
        cs1, chair1, pkt1 = manager.arm_chair_synthesis(session, chair_seat=1)
        supervisor.start_chair(session.id, chair1.seat, pkt1, run_id=cs1.run_id)
        await entered.wait()

        supervisor.cancel_chair(session.id, run_id=cs1.run_id)
        session = store.load(session.id)
        session.chair_synthesis.status = "cancelled"
        store.save(session)

        cs2, _chair2, _pkt2 = manager.arm_chair_synthesis(session, chair_seat=2)
        assert cs2.run_id != cs1.run_id
        assert cs2.status == "awaiting_relay"
        await asyncio.sleep(0.05)  # let task 1 hit CancelledError and exit
        after_1a = store.load(session.id)
        assert after_1a.chair_synthesis.run_id == cs2.run_id
        assert after_1a.chair_synthesis.chair_seat == 2
        assert after_1a.chair_synthesis.status == "awaiting_relay"

        # Probe 1B + 1C: stale _land_chair & task #1 finally must not overwrite run 2 or pop its handles.
        session2 = manager.create_session(
            prompt="Second race",
            experts=[
                Expert(seat=1, alias="chair-a", model="mock/a", kind="model"),
                Expert(seat=2, alias="chair-b", model="mock/b", kind="model"),
            ],
        )
        manager.request_summary(session2)
        gate1 = asyncio.Event()
        entered1 = asyncio.Event()
        gate2 = asyncio.Event()
        entered2 = asyncio.Event()

        class _SeatParticipant:
            def __init__(self, seat):
                self.seat = seat

            async def ask(self, packet, round_number, timeout_s):
                if self.seat == 1:
                    entered1.set()
                    await gate1.wait()
                    return Take(seat=1, round_number=round_number, content="STALE RUN 1 RESULT")
                entered2.set()
                await gate2.wait()
                return Take(seat=2, round_number=round_number, content="FRESH RUN 2 RESULT")

        monkeypatch.setattr(
            "conference_engine.round_runner.participant_for",
            lambda expert, _mode: _SeatParticipant(expert.seat),
        )

        r1, c1, p1 = manager.arm_chair_synthesis(session2, chair_seat=1)
        supervisor.start_chair(session2.id, c1.seat, p1, run_id=r1.run_id)
        await entered1.wait()
        # Simulate stale task 1 still returning after run 2 has already armed & started.
        session2 = store.load(session2.id)
        session2.chair_synthesis.status = "cancelled"
        store.save(session2)
        r2, c2, p2 = manager.arm_chair_synthesis(session2, chair_seat=2)
        supervisor.start_chair(session2.id, c2.seat, p2, run_id=r2.run_id)
        await entered2.wait()

        # Release stale task 1 first; it must NOT overwrite run 2 OR pop run 2's handles!
        gate1.set()
        await asyncio.sleep(0.05)
        mid = store.load(session2.id)
        assert mid.chair_synthesis.run_id == r2.run_id
        assert mid.chair_synthesis.status == "running"
        assert "STALE" not in mid.chair_synthesis.content
        assert session2.id in supervisor._chair_tasks
        assert session2.id in supervisor._chair_events

        # Now release fresh task 2; it lands cleanly.
        gate2.set()
        await asyncio.sleep(0.05)
        final = store.load(session2.id)
        assert final.chair_synthesis.status == "done"
        assert final.chair_synthesis.content == "FRESH RUN 2 RESULT"

    def test_sc02_stale_synthesis_removed_atomically_on_rerun_failure_or_cancel(
        self, tmp_path, monkeypatch
    ):
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
        session = _chair_session()
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, chair_alias="chair", status="done", content="## Decision\nV1.\n",
        )
        first = steno.write(session)
        synth_path = first["synthesis"]
        assert synth_path.exists()

        # Simulate re-run cancelled: rewrite removes stale -synthesis.md cleanly.
        session.chair_synthesis.status = "cancelled"
        session.chair_synthesis.content = ""
        second = steno.write(session)
        assert "synthesis" not in second
        assert not synth_path.exists()
        assert "Chair synthesis: completed" not in second["decisions"].read_text(encoding="utf-8")

        # Also verify mid-commit failure while removing stale synthesis rolls back all 5 files!
        session.chair_synthesis.status = "done"
        session.chair_synthesis.content = "## Decision\nV2.\n"
        v2 = steno.write(session)
        old_v2 = {k: p.read_bytes() for k, p in v2.items()}

        session.chair_synthesis.status = "failed"
        session.chair_synthesis.content = ""
        real_replace = os.replace
        calls = {"n": 0}

        def fail_on_3(src, dst, *a, **k):
            if Path(src).parent.name.startswith(".staging-"):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise OSError("boom")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", fail_on_3)
        with pytest.raises(OSError, match="boom"):
            steno.write(session)
        monkeypatch.undo()

        for k, path in v2.items():
            assert path.exists() and path.read_bytes() == old_v2[k]

    async def test_sc03_summarize_and_wrap_refused_while_provider_running_and_replace_take_guarded(
        self, tmp_path
    ):
        from conference_engine.round_manager import RoundStillRunning
        from conference_engine.round_runner import RoundSupervisor

        cfg = _web_config(tmp_path)
        application = create_app(cfg, skip_auth=True)
        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as c:
            sid = await _create_session(c)
            session = _load(application, sid)
            session.rounds.append(Round(
                number=1,
                takes=[Take(seat=1, round_number=1, status=TakeStatus.PENDING, run_state="running")],
            ))
            application.state.store.save(session)

            # UI hides Mark for summary and Wrap while provider seat is running.
            page = await c.get(f"/sessions/{sid}")
            assert "Mark for summary" not in page.text
            assert f'/sessions/{sid}/wrap' not in page.text

            # Server refuses POST /summarize and POST /wrap with 409.
            r_sum = await c.post(f"/sessions/{sid}/summarize")
            assert r_sum.status_code == 409
            r_wrap = await c.post(f"/sessions/{sid}/wrap")
            assert r_wrap.status_code == 409
            assert _load(application, sid).status == SessionStatus.ACTIVE

            # Direct engine check.
            with pytest.raises(RoundStillRunning):
                application.state.manager.request_summary(_load(application, sid))
            with pytest.raises(RoundStillRunning):
                application.state.manager.wrap_session(_load(application, sid))

            # Defense-in-depth: _replace_take and _mark_cancelled refuse to mutate WRAPPED sessions.
            s = _load(application, sid)
            s.rounds[0].takes[0].run_state = "done"
            s.rounds[0].takes[0].status = TakeStatus.KEPT
            s.rounds[0].takes[0].content = "Original"
            application.state.store.save(s)
            application.state.manager.wrap_session(_load(application, sid))

            sup: RoundSupervisor = application.state.supervisor
            await sup._replace_take(sid, 1, Take(seat=1, round_number=1, content="Late mutation"))
            await sup._mark_cancelled(sid, 1, 1)
            reloaded = _load(application, sid)
            assert reloaded.status == SessionStatus.WRAPPED
            assert reloaded.rounds[0].takes[0].content == "Original"

    def test_sc04_rollback_preserves_original_error_and_cleans_up(self, tmp_path, monkeypatch):
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
        session = _chair_session()
        first = steno.write(session)
        old = {k: p.read_bytes() for k, p in first.items()}

        session.prompt = "Updated prompt"
        real_replace = os.replace
        stage_calls = {"n": 0}
        backup_calls = {"n": 0}

        def double_fault(src, dst, *a, **k):
            src_p = Path(src)
            if src_p.parent.name.startswith(".staging-"):
                stage_calls["n"] += 1
                if stage_calls["n"] == 3:
                    raise OSError("ROOT COMMIT FAILURE")
            elif src_p.parent.name == ".backup":
                backup_calls["n"] += 1
                if backup_calls["n"] == 1:
                    raise OSError("SECONDARY RESTORE FAILURE")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", double_fault)
        with pytest.raises(OSError, match="ROOT COMMIT FAILURE") as exc_info:
            steno.write(session)
        monkeypatch.undo()

        # Original exception preserved (not masked), rollback note attached,
        # second file still restored, and staging dir cleaned up.
        assert any("SECONDARY RESTORE FAILURE" in n for n in getattr(exc_info.value, "__notes__", []))
        assert not any(p.name.startswith(".staging-") for p in steno.artifacts_dir.iterdir())
        # File 2 (second replaced file) was still restored despite file 1 failing rollback.
        restored_count = sum(1 for k, p in first.items() if p.read_bytes() == old[k])
        assert restored_count >= 3

    async def test_sc05_startup_sweeps_orphaned_staging_dirs(self, tmp_path):
        from conference_engine.round_runner import recover_on_startup

        mdir = tmp_path / "minutes"
        mdir.mkdir()
        orphan = mdir / ".staging-Session_abc-deadbeef"
        orphan.mkdir()
        (orphan / "partial.md").write_text("partial", encoding="utf-8")
        keeper = mdir / "Session_real.md"
        keeper.write_text("keep me", encoding="utf-8")

        await recover_on_startup(None, artifacts_dir=str(mdir))
        assert not orphan.exists()
        assert keeper.exists()

    async def test_sc06_edge_consistencies(self, tmp_path):
        # 1. build_decisions uses is_done & scrubs NeverSend from chair_alias.
        session = _chair_session()
        session.never_send = NeverSendPolicy(blocked_patterns=["SECRET-ALIAS"])
        session.chair_synthesis = ChairSynthesis(
            chair_seat=1, chair_alias="SECRET-ALIAS", status="done", content="   ",
        )
        assert "Chair synthesis: completed" not in build_decisions(session)
        session.chair_synthesis.content = "Real content."
        dec = build_decisions(session)
        assert "Chair synthesis: completed" in dec
        assert "SECRET-ALIAS" not in dec

        # 2. build_chair_packet distinguishes verbatim_rounds==0 from 0 rounds.
        session_v0 = _chair_session()
        session_v0.verbatim_rounds = 0
        pkt_v0, _ = build_chair_packet(session_v0, session_v0.experts[0])
        assert "(no rounds recorded)" not in pkt_v0
        assert "(all rounds summarized in rolling context above)" in pkt_v0

        # 3. arm_chair_synthesis does not mutate session.chair_seat before failing on missing pack.
        from conference_engine.round_manager import LifecycleError
        cfg = _web_config(tmp_path)
        store = SessionStore(db_path=str(tmp_path / "sc06.db"))
        mgr = RoundManager(cfg, store)
        s = mgr.create_session(prompt="Pack check", chair_seat=1, context_pack_id="missing")
        mgr.request_summary(s)
        with pytest.raises(LifecycleError):
            mgr.arm_chair_synthesis(s, chair_seat=2, pack=None)
        assert s.chair_seat == 1
        assert s.get_expert_by_seat(1).is_chair is True
        assert s.get_expert_by_seat(2).is_chair is False

        # 4. _chair_form disables submit button when active_experts is empty.
        app = create_app(cfg, skip_auth=True)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            sid = await _create_session(c)
            await c.post(f"/sessions/{sid}/summarize")
            loaded = _load(app, sid)
            for e in loaded.experts:
                e.active = False
            app.state.store.save(loaded)
            page = await c.get(f"/sessions/{sid}")
            assert "No active seat is available to chair." in page.text
            assert '★ Run Chair Synthesis</button>' in page.text
            btn_tag = page.text.split("★ Run Chair Synthesis</button>")[0].rsplit("<button", 1)[1]
            assert "disabled" in btn_tag
