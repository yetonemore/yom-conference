"""Slice B acceptance: markdown copy, templates, grouped picker, relay, UX/prefix.

Five areas, one class each. Everything runs against mocks and a tmp SQLite —
no provider, no live Gateway (conftest strips the env). The web tests use the
same ASGITransport pattern as Slice A; the prefix tests add a trusted proxy
peer and X-Forwarded-Prefix exactly like test_gateway_front.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.context_pack import ContextItem, ContextItemKind, ContextPack
from conference_engine.gateway import friendly_error_message
from conference_engine.markdown_render import (
    parse_markdown_segments,
    render_markdown_safe,
)
from conference_engine.models import (
    ContextMode,
    EgressTier,
    Expert,
    NeverSendPolicy,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.packet_builder import build_packet_for_seat
from conference_engine.round_manager import RoundManager
from conference_engine.round_runner import recover_on_startup
from conference_engine.session_store import SessionStore
from conference_engine.templates_store import (
    MAX_TEMPLATE_IMPORT_BYTES,
    TemplateError,
    builtin_starters,
    export_template_yaml,
    parse_templates_payload,
    sync_templates_from_dir,
    validate_template_dict,
)
from conference_engine.web.app import create_app

PREFIX = "/s/conference"
SECRET = "gateway-front-secret-0123456789ab"

_MACHINES = {
    "machines": [
        {
            "machine_id": "hub", "name": "Studio", "connected": True,
            "surfaces": [
                {"id": "room-grk", "label": "Grok", "kind": "grok", "live": True},
                {"id": "room-opus", "label": "Opus", "kind": "claude", "live": False},
            ],
        },
        {
            "machine_id": "lab", "name": "Lab", "connected": True,
            "surfaces": [
                {"id": "room-qwen", "label": "Qwen", "kind": "qwen", "live": True},
            ],
        },
    ]
}


# --- helpers ----------------------------------------------------------------


def _web_config(tmp_path, **overrides) -> EngineConfig:
    panel = [
        Expert(seat=1, alias="alpha-strategist", model="mock/test"),
        Expert(seat=2, alias="beta-contrarian", model="mock/test"),
        Expert(seat=3, alias="gamma-analyst", model="mock/test"),
    ]
    cfg = EngineConfig(
        panel=panel,
        provider_mode="mock",
        max_rounds=5,
        max_experts=5,
        typical_experts=3,
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"),
        resource_log_dir=str(tmp_path / "resources"),
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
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


@pytest.fixture
def gw_app(tmp_path):
    cfg = _web_config(tmp_path, gateway_opt_in=True)
    application = create_app(cfg, skip_auth=True)
    application.state.machines_payload = _MACHINES
    return application


@pytest.fixture
async def gw_client(gw_app):
    async with AsyncClient(
        transport=ASGITransport(app=gw_app), base_url="http://test"
    ) as c:
        yield c


async def _create_session(client, **form) -> str:
    data = {"prompt": "Design the thing.", "selected_seats": ["1"]}
    data.update(form)
    resp = await client.post("/sessions", data=data)
    assert resp.status_code == 303, resp.text
    return resp.headers["location"].rstrip("/").split("/")[-1]


async def _wait_for(predicate, timeout_s: float = 3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _load(app, sid):
    return app.state.store.load(sid)


# --- §1 markdown renderer + per-segment copy --------------------------------


class TestMarkdownSegmentCopy:
    def test_escape_first_blocks_xss(self):
        out = str(render_markdown_safe('<script>alert(1)</script> <img src=x onerror=alert(1)>'))
        assert "<script>" not in out
        assert "<img" not in out
        assert "&lt;script&gt;" in out
        assert "&lt;img" in out

    def test_javascript_link_stays_plain_text(self):
        out = str(render_markdown_safe("[click](javascript:alert(1))"))
        assert "<a " not in out
        assert "javascript:" in out  # visible as escaped text, never an href

    def test_http_link_gets_noopener(self):
        out = str(render_markdown_safe("[docs](https://example.com/x)"))
        assert '<a href="https://example.com/x"' in out
        assert 'rel="noopener noreferrer"' in out

    def test_data_and_protocol_relative_links_refused(self):
        for url in ("data:text/html,<script>", "//evil.example/x", "vbscript:msgbox"):
            out = str(render_markdown_safe(f"[x]({url})"))
            assert "<a " not in out, url

    def test_each_copyable_segment_has_raw_copy_button(self):
        md = (
            "A paragraph with **bold**.\n\n"
            "- one\n- two\n\n"
            "```python\nprint('hi')\n```\n\n"
            "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
            "> quoted line\n"
        )
        out = str(render_markdown_safe(md))
        assert out.count("seg-copy-btn") == 5
        assert 'aria-label="Copy paragraph"' in out
        assert 'aria-label="Copy list"' in out
        assert 'aria-label="Copy code block"' in out
        assert 'aria-label="Copy table"' in out
        assert 'aria-label="Copy blockquote"' in out
        # The copy payload is the RAW markdown, html-escaped — not the render.
        assert "**bold**" in out
        assert "```python" in out

    def test_heading_and_hr_are_not_wrapped(self):
        segs = parse_markdown_segments("# Title\n\n---\n\nBody.")
        kinds = [s.kind for s in segs]
        assert kinds == ["heading", "hr", "paragraph"]
        out = str(render_markdown_safe("# Title\n\n---\n\nBody."))
        assert out.count("md-seg ") == 1  # only the paragraph is wrapped

    def test_headings_map_to_h4_h6(self):
        out = str(render_markdown_safe("# One\n\n### Three\n\n###### Six"))
        assert "<h4>" in out and "<h6>" in out
        assert "<h1>" not in out and "<h2>" not in out and "<h3>" not in out

    def test_inline_code_protected_from_formatting(self):
        out = str(render_markdown_safe("use `**not bold**` here"))
        assert "<code>**not bold**</code>" in out
        assert "<strong>" not in out

    def test_closing_hashes_do_not_eat_sharp_language(self):
        out = str(render_markdown_safe("## C# notes ##"))
        assert "C# notes" in out

    def test_linear_on_adversarial_backtick_runs(self):
        # Thousands of unmatched runs must not backtrack quadratically.
        text = "`" * 1 + " x " * 4000
        start = time.monotonic()
        out = str(render_markdown_safe(text))
        assert time.monotonic() - start < 2.0
        assert out  # rendered something, did not raise

    def test_empty_and_odd_input_never_raises(self):
        assert str(render_markdown_safe("")) == ""
        assert str(render_markdown_safe(None)) == ""
        str(render_markdown_safe("```\nunclosed fence"))
        str(render_markdown_safe("| a |\n|---|\n| b | c | d |"))

    async def test_session_body_renders_markdown_with_raw_toggle(self, client, app):
        sid = await _create_session(client)
        resp = await client.post(f"/sessions/{sid}/round")
        assert resp.status_code == 303
        page = await client.get(f"/sessions/{sid}")
        html = page.text
        assert 'class="take-md"' in html
        assert 'class="take-raw"' in html
        assert "take-raw-toggle" in html
        assert "⧉ Copy take" in html
        assert 'data-layout-choice="grid"' in html
        assert 'data-layout-choice="stack"' in html
        # The Raw toggle checkbox carries no name — it never posts to the server.
        raw_input = html.split('class="take-raw-toggle"')[1].split(">")[0]
        assert "name=" not in raw_input


# --- §2 session templates ----------------------------------------------------


class TestTemplatesCRUD:
    async def test_four_starters_seeded(self, client, app):
        resp = await client.get("/templates")
        assert resp.status_code == 200
        for name in (
            "Architecture / Feature Design", "UI / Web Critique",
            "Code / Security Audit", "Quick Blind Brainstorm",
        ):
            assert name in resp.text
        tpls = app.state.store.list_templates()
        assert len(tpls) == 4
        assert all(t.is_builtin for t in tpls)

    async def test_create_edit_delete_roundtrip(self, client, app):
        resp = await client.post("/templates", data={
            "id": "my-review", "name": "My Review", "description": "d",
            "context_mode": "1", "max_rounds": "7", "verbatim_rounds": "3",
            "opening_preamble": "Review carefully.",
        })
        assert resp.status_code == 303
        tpl = app.state.store.load_template("my-review")
        assert tpl is not None and tpl.max_rounds == 7
        assert not tpl.is_builtin
        created = tpl.created_at

        resp = await client.post("/templates/my-review", data={
            "name": "My Review v2", "context_mode": "1",
            "max_rounds": "9", "verbatim_rounds": "3",
        })
        assert resp.status_code == 303
        tpl = app.state.store.load_template("my-review")
        assert tpl.name == "My Review v2" and tpl.max_rounds == 9
        assert tpl.created_at == created  # edit preserves creation stamp

        resp = await client.post("/templates/my-review/delete")
        assert resp.status_code == 303
        assert app.state.store.load_template("my-review") is None

    async def test_invalid_and_duplicate_id_refused(self, client, app):
        resp = await client.post("/templates", data={"id": "Bad Id!", "name": "X"})
        assert resp.status_code == 400
        assert "slug" in resp.text
        resp = await client.post("/templates", data={
            "id": "arch-feature-design", "name": "Clash",
        })
        assert resp.status_code == 400

    async def test_duplicate_makes_editable_copy(self, client, app):
        resp = await client.post("/templates/arch-feature-design/duplicate")
        assert resp.status_code == 303
        copy = app.state.store.load_template("arch-feature-design-copy")
        assert copy is not None
        assert not copy.is_builtin
        assert "(copy)" in copy.name

    async def test_import_paste_and_file(self, client, app):
        payload = export_template_yaml(builtin_starters()[0])
        payload = payload.replace("arch-feature-design", "imported-paste")
        resp = await client.post("/templates/import", data={"template_paste": payload})
        assert resp.status_code == 303
        assert app.state.store.load_template("imported-paste") is not None

        file_payload = payload.replace("imported-paste", "imported-file")
        resp = await client.post(
            "/templates/import",
            files={"template_file": ("t.yaml", file_payload.encode(), "application/x-yaml")},
        )
        assert resp.status_code == 303
        assert app.state.store.load_template("imported-file") is not None

    async def test_import_oversize_and_garbage_refused(self, client, app):
        big = "x" * (MAX_TEMPLATE_IMPORT_BYTES + 1)
        resp = await client.post("/templates/import", data={"template_paste": big})
        assert resp.status_code == 400
        resp = await client.post("/templates/import", data={"template_paste": "::: not yaml :::"})
        assert resp.status_code == 400

    async def test_restore_starters_overwrites_edits(self, client, app):
        await client.post("/templates/arch-feature-design", data={
            "name": "Renamed Starter", "context_mode": "1",
        })
        assert app.state.store.load_template("arch-feature-design").name == "Renamed Starter"
        resp = await client.post("/templates/restore-starters")
        assert resp.status_code == 303
        assert (
            app.state.store.load_template("arch-feature-design").name
            == "Architecture / Feature Design"
        )

    async def test_export_headers_and_bundle(self, client, app):
        resp = await client.get("/templates/export.yaml")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert 'attachment; filename="conference-templates.yaml"' in resp.headers["content-disposition"]
        bundle = yaml.safe_load(resp.text)
        assert len(bundle["templates"]) == 4

        resp = await client.get("/templates/arch-feature-design/export.json")
        assert resp.status_code == 200
        assert 'filename="arch-feature-design.json"' in resp.headers["content-disposition"]

    def test_folder_sync_inserts_only_valid_new(self, tmp_path, store):
        tdir = tmp_path / "templates"
        tdir.mkdir()
        good = builtin_starters()[0]
        good.id = "synced-good"
        (tdir / "good.yaml").write_text(export_template_yaml(good), encoding="utf-8")
        (tdir / "bad.json").write_text("{not json", encoding="utf-8")
        (tdir / ".hidden.yaml").write_text(export_template_yaml(good), encoding="utf-8")
        (tdir / "big.yaml").write_text("x" * (MAX_TEMPLATE_IMPORT_BYTES + 1), encoding="utf-8")
        (tdir / "notes.txt").write_text("ignore me", encoding="utf-8")
        # An existing id must never be clobbered by a folder file.
        existing = builtin_starters()[0]
        existing.id = "synced-good"
        existing.name = "UI Edit Wins"
        store.save_template(existing)

        inserted = sync_templates_from_dir(store, str(tdir))
        assert inserted == 0  # the only valid file's id already exists
        assert store.load_template("synced-good").name == "UI Edit Wins"

        store.delete_template("synced-good")
        inserted = sync_templates_from_dir(store, str(tdir))
        assert inserted == 1
        synced = store.load_template("synced-good")
        assert synced is not None and not synced.is_builtin

    async def test_chips_prefill_and_unknown_banner(self, client, app):
        resp = await client.get("/sessions/new?template=arch-feature-design")
        assert resp.status_code == 200
        assert 'name="template_id" value="arch-feature-design"' in resp.text
        assert "Treat the attached" in resp.text  # preamble pre-filled
        assert "is-active" in resp.text
        resp = await client.get("/sessions/new?template=nope")
        assert resp.status_code == 200
        assert "was not found" in resp.text

    async def test_session_keeps_its_own_template_copy(self, client, app):
        sid = await _create_session(
            client,
            template_id="arch-feature-design",
            opening_preamble="Custom preamble for this session.",
            procedure_rules="Attack the weakest proposal.",
            context_mode="1",
        )
        session = _load(app, sid)
        assert session.template_id == "arch-feature-design"
        assert session.opening_preamble == "Custom preamble for this session."
        assert session.procedure_rules == "Attack the weakest proposal."
        # Editing the template afterwards never rewrites the running session.
        await client.post("/templates/arch-feature-design", data={
            "name": "Changed", "context_mode": "1", "opening_preamble": "Different now.",
        })
        assert _load(app, sid).opening_preamble == "Custom preamble for this session."

    def test_preamble_and_rules_filtered_before_egress(self):
        relay = Expert(seat=2, alias="web", model="web-chat", kind="relay")
        session = Session(
            prompt="p", experts=[Expert(seat=1, alias="a", model="mock/test", kind="mock"), relay],
            status=SessionStatus.ACTIVE, anonymity=False,
            context_mode=ContextMode.PACK,
            opening_preamble="Secret token ACME-SECRET must not leave.",
            procedure_rules="Round 1: diverge.",
            never_send=NeverSendPolicy(blocked_patterns=["ACME-SECRET"]),
        )
        packet, _audit = build_packet_for_seat(session, 1, relay)
        assert "ACME-SECRET" not in packet
        assert "=== PROCEDURE RULES ===" in packet
        assert "Round 1: diverge." in packet

    def test_validate_rejects_bad_bounds(self):
        base = {"id": "ok-id", "name": "Ok"}
        with pytest.raises(TemplateError):
            validate_template_dict({**base, "max_rounds": "99"})
        with pytest.raises(TemplateError):
            validate_template_dict({**base, "context_mode": "9"})
        with pytest.raises(TemplateError):
            validate_template_dict({**base, "anonymity_default": "yes"})
        tpl = validate_template_dict(base)
        assert tpl.max_rounds == 10 and tpl.anonymity_default is True

    def test_parse_payload_shapes_and_caps(self):
        one = export_template_yaml(builtin_starters()[0])
        assert len(parse_templates_payload(one.encode())) == 1
        bundle = yaml.safe_dump({"templates": [
            {"id": f"t{i}", "name": f"T{i}"} for i in range(3)
        ]})
        assert len(parse_templates_payload(bundle.encode())) == 3
        with pytest.raises(TemplateError):
            parse_templates_payload(b"\x00binary")
        with pytest.raises(TemplateError):
            parse_templates_payload(b"")


# --- §3 grouped picker + favorites + any-seat chair --------------------------


class TestGroupedPickerAndChair:
    async def test_groups_carry_live_total_badges(self, gw_client):
        resp = await gw_client.get("/sessions/new")
        assert resp.status_code == 200
        assert "Studio" in resp.text and "Lab" in resp.text
        assert "1 live / 2" in resp.text  # Studio: Grok live, Opus offline
        assert "1 live / 1" in resp.text  # Lab: Qwen live
        assert "Studio · Grok · live" in resp.text
        assert "Studio · Opus · offline" in resp.text

    async def test_favorite_floats_to_top_and_toggles_back(self, gw_client, gw_app):
        resp = await gw_client.post("/picker-prefs", data={"pref_action": "favorite:hub~room-grk"})
        assert resp.status_code == 303
        page = await gw_client.get("/sessions/new")
        assert "★ Favorites" in page.text
        fav_block = page.text.split("★ Favorites")[1].split("</details>")[0]
        assert "hub~room-grk" in fav_block
        # Toggle again removes it from favorites.
        await gw_client.post("/picker-prefs", data={"pref_action": "favorite:hub~room-grk"})
        page = await gw_client.get("/sessions/new")
        assert "★ Favorites" not in page.text

    async def test_hidden_drawer_and_unhide(self, gw_client, gw_app):
        await gw_client.post("/picker-prefs", data={"pref_action": "hidden:lab~room-qwen"})
        page = await gw_client.get("/sessions/new")
        assert "Hidden surfaces (1)" in page.text
        drawer = page.text.split("Hidden surfaces")[1].split("</details>")[0]
        assert "lab~room-qwen" in drawer
        assert "Unhide" in drawer
        await gw_client.post("/picker-prefs", data={"pref_action": "hidden:lab~room-qwen"})
        page = await gw_client.get("/sessions/new")
        assert "Hidden surfaces" not in page.text

    async def test_panel_seat_favorite_persists(self, client, app):
        await client.post("/picker-prefs", data={"pref_action": "favorite:panel~2"})
        page = await client.get("/sessions/new")
        assert "★ Favorites" in page.text
        assert app.state.store.get_picker_prefs()["panel~2"]["favorite"] is True

    async def test_bad_pref_refused(self, client):
        resp = await client.post("/picker-prefs", data={"pref_action": "delete:hub~room-grk"})
        assert resp.status_code == 400
        resp = await client.post("/picker-prefs", data={"pref_action": "favorite:"})
        assert resp.status_code == 400

    async def test_gateway_chair_resolves_to_real_seat(self, gw_client, gw_app):
        sid = await _create_session(
            gw_client, gateway_pick=["hub~room-grk"], chair_seat="gw:hub~room-grk",
        )
        session = _load(gw_app, sid)
        gw_expert = next(e for e in session.experts if e.kind == "gateway")
        assert session.chair_seat == gw_expert.seat

    async def test_relay_chair_resolves_to_real_seat(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha", chair_seat="relay:1")
        session = _load(app, sid)
        relay = next(e for e in session.experts if e.kind == "relay")
        assert session.chair_seat == relay.seat

    async def test_ghost_gateway_chair_refused(self, gw_client):
        resp = await gw_client.post("/sessions", data={
            "prompt": "p", "selected_seats": ["1"], "chair_seat": "gw:hub~room-opus",
        })
        assert resp.status_code == 400
        assert "chair_seat" in resp.text

    async def test_non_numeric_chair_refused(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "p", "selected_seats": ["1"], "chair_seat": "abc",
        })
        assert resp.status_code == 400
        assert "chair_seat" in resp.text

    async def test_relay_chair_out_of_range_refused(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "p", "selected_seats": ["1"],
            "relay_labels": "One", "chair_seat": "relay:2",
        })
        assert resp.status_code == 400
        assert "chair_seat" in resp.text


# --- §4 web-chat manual relay ------------------------------------------------


class TestWebChatRelay:
    async def test_relay_seat_creation_and_tier(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha, Web Chat Beta")
        session = _load(app, sid)
        relays = [e for e in session.experts if e.kind == "relay"]
        assert len(relays) == 2
        assert all(e.model == "web-chat" for e in relays)
        assert all(e.egress_tier == EgressTier.EXTERNAL_API for e in relays)

    async def test_three_relays_refused(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "p", "selected_seats": ["1"], "relay_labels": "a\nb\nc",
        })
        assert resp.status_code == 400
        assert "At most 2 relay seats" in resp.text

    async def test_round_arms_awaiting_relay_and_backgrounds(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        resp = await client.post(f"/sessions/{sid}/round")
        assert resp.status_code == 303  # returned immediately, not blocked on relay
        session = _load(app, sid)
        relay_take = next(t for t in session.rounds[-1].takes if t.seat == 2)
        assert relay_take.run_state == "awaiting_relay"
        assert relay_take.status == TakeStatus.PENDING
        # The mock sibling lands on its own; the relay never dispatches.
        landed = await _wait_for(
            lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done"
        )
        assert landed
        assert _load(app, sid).rounds[-1].takes[1].run_state == "awaiting_relay"

    async def test_awaiting_relay_survives_restart_recovery(self, tmp_path, store):
        cfg = _web_config(tmp_path)
        manager = RoundManager(cfg, store)
        relay = Expert(seat=2, alias="web", model="web-chat", kind="relay")
        session = manager.create_session(
            prompt="p",
            experts=[Expert(seat=1, alias="a", model="mock/test", kind="mock"), relay],
        )
        manager.arm_round(session)
        recovered = await recover_on_startup(store)
        assert recovered >= 1  # the queued mock seat was mopped up
        reloaded = store.load(session.id)
        relay_take = next(t for t in reloaded.rounds[-1].takes if t.seat == 2)
        assert relay_take.run_state == "awaiting_relay"
        assert relay_take.status == TakeStatus.PENDING
        mock_take = next(t for t in reloaded.rounds[-1].takes if t.seat == 1)
        assert mock_take.run_state != "queued"

    async def test_packet_route_headers_and_download(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        resp = await client.get(f"/sessions/{sid}/relay/2/packet")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-type"].startswith("text/markdown")
        assert "Design the thing." in resp.text
        resp = await client.get(f"/sessions/{sid}/relay/2/packet?download=1")
        assert (
            f'filename="relay-session-{sid}-r1-seat2.md"'
            in resp.headers["content-disposition"]
        )

    async def test_packet_route_guards(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        assert (await client.get(f"/sessions/{sid}/relay/1/packet")).status_code == 404
        assert (await client.get("/sessions/nope/relay/2/packet")).status_code == 404
        # A referenced pack that cannot load fails closed.
        session = _load(app, sid)
        session.context_pack_id = "missing-pack-id"
        app.state.store.save(session)
        resp = await client.get(f"/sessions/{sid}/relay/2/packet")
        assert resp.status_code == 409
        assert "refused" in resp.text

    async def test_packet_filters_confidential_for_relay(self, client, app):
        sid = await _create_session(
            client, relay_labels="Web Chat Alpha", context_mode="1",
            pack_title="Brief", pack_item_label="Secret plan",
            pack_item_content="CONFIDENTIAL-PLAN-TEXT", pack_item_tag="confidential",
        )
        await client.post(f"/sessions/{sid}/round")
        resp = await client.get(f"/sessions/{sid}/relay/2/packet")
        assert resp.status_code == 200
        assert "CONFIDENTIAL-PLAN-TEXT" not in resp.text
        assert "OMITTED BY EGRESS POLICY" in resp.text

    async def test_paste_back_lands_and_unlocks_curation(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        await _wait_for(lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done")
        resp = await client.post(
            f"/sessions/{sid}/round/relay/2",
            data={"relay_content": "Here is my **relay** take."},
        )
        assert resp.status_code == 303
        take = next(t for t in _load(app, sid).rounds[-1].takes if t.seat == 2)
        assert take.status == TakeStatus.KEPT
        assert take.run_state == "done"
        assert "relay" in take.content
        page = await client.get(f"/sessions/{sid}")
        assert "Curate" in page.text  # human gate is now reachable

    async def test_paste_anonymity_redacts_own_signature(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha", anonymity="on")
        await client.post(f"/sessions/{sid}/round")
        await _wait_for(lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done")
        await client.post(
            f"/sessions/{sid}/round/relay/2",
            data={"relay_content": "Web Chat Alpha: my answer.\n\nThe body stays."},
        )
        take = next(t for t in _load(app, sid).rounds[-1].takes if t.seat == 2)
        assert take.identity_redacted is True
        assert "Web Chat Alpha" not in take.content
        assert "The body stays." in take.content
        assert "Web Chat Alpha" in take.supervisor_only  # original kept for supervisor

    async def test_paste_quarantines_raw_event_stream(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        await _wait_for(lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done")
        stream = '{"type":"assistant","text":"hi"}\n{"type":"result","ok":true}'
        await client.post(f"/sessions/{sid}/round/relay/2", data={"relay_content": stream})
        take = next(t for t in _load(app, sid).rounds[-1].takes if t.seat == 2)
        assert take.status == TakeStatus.FAILED
        assert "raw event stream" in take.content
        assert stream in take.supervisor_only

    async def test_skip_marks_failed(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        resp = await client.post(
            f"/sessions/{sid}/round/relay/2", data={"relay_action": "skip"},
        )
        assert resp.status_code == 303
        take = next(t for t in _load(app, sid).rounds[-1].takes if t.seat == 2)
        assert take.status == TakeStatus.FAILED
        assert take.stop_reason == "relay_skipped"
        assert "relay skipped" in take.content

    async def test_empty_and_oversize_paste_refused(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        resp = await client.post(f"/sessions/{sid}/round/relay/2", data={"relay_content": "  "})
        assert resp.status_code == 400
        big = "x" * (512 * 1024 + 1)
        resp = await client.post(f"/sessions/{sid}/round/relay/2", data={"relay_content": big})
        assert resp.status_code == 400
        assert "too large" in resp.text

    async def test_second_paste_refused_not_awaiting(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        await _wait_for(lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done")
        await client.post(f"/sessions/{sid}/round/relay/2", data={"relay_content": "first"})
        resp = await client.post(f"/sessions/{sid}/round/relay/2", data={"relay_content": "second"})
        assert resp.status_code == 409
        assert "not awaiting" in resp.text

    async def test_relay_card_markup_present(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        page = await client.get(f"/sessions/{sid}")
        assert 'data-run-state="awaiting_relay"' in page.text
        assert "⧉ Copy Relay Packet" in page.text
        assert "⬇ Download .md" in page.text
        assert "Submit Relay Take" in page.text
        assert "Skip / Mark Failed" in page.text


# --- §5 responsive UX, friendly errors, prefix -------------------------------


class TestResponsiveAndPrefix:
    async def test_prefix_on_nav_chips_and_forms(self, tmp_path):
        cfg = _web_config(
            tmp_path, gateway_assertion_secret=SECRET, trusted_proxies=["127.0.0.1", "::1"],
        )
        application = create_app(cfg, skip_auth=True)
        transport = ASGITransport(app=application, client=("127.0.0.1", 443))
        headers = {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "gw.example",
            "X-Forwarded-Prefix": PREFIX,
        }
        async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as c:
            page = await c.get("/sessions/new")
            assert f'{PREFIX}/templates' in page.text
            assert f'{PREFIX}/sessions/new?template=' in page.text
            assert f'action="{PREFIX}/picker-prefs"' in page.text
            assert f'action="{PREFIX}/sessions"' in page.text

            tpls = await c.get("/templates")
            assert f'{PREFIX}/templates/new' in tpls.text
            assert f'{PREFIX}/templates/export.yaml' in tpls.text

            sid = await _create_session(c, relay_labels="Web Chat Alpha")
            await c.post(f"/sessions/{sid}/round")
            session_page = await c.get(f"/sessions/{sid}")
            assert f"{PREFIX}/sessions/{sid}/relay/2/packet?download=1" in session_page.text
            assert f'action="{PREFIX}/sessions/{sid}/round/relay/2"' in session_page.text

    async def test_zero_js_fallback_on_new_forms(self, client, app):
        page = await client.get("/templates")
        assert 'method="post"' in page.text
        assert f'action="/templates/import"' in page.text
        assert f'action="/templates/restore-starters"' in page.text
        new = await client.get("/templates/new")
        assert 'method="post"' in new.text and 'action="/templates"' in new.text

        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        session_page = await client.get(f"/sessions/{sid}")
        # Relay paste + skip forms keep a plain method/action alongside hx-post.
        assert f'action="/sessions/{sid}/round/relay/2"' in session_page.text
        assert session_page.text.count(f'action="/sessions/{sid}/round/relay/2"') >= 2

    def test_friendly_error_message_keeps_legacy_framing(self):
        assert friendly_error_message(asyncio.TimeoutError()) == "Request timed out"
        assert friendly_error_message(TimeoutError()) == "Request timed out"
        assert friendly_error_message(RuntimeError("boom")) == "RuntimeError"
        assert friendly_error_message(ValueError("x")) == "ValueError"
        req = httpx.Request("GET", "https://x.example")
        resp = httpx.Response(502, request=req)
        status_err = httpx.HTTPStatusError("bad", request=req, response=resp)
        assert friendly_error_message(status_err) == "Gateway rejected the request (HTTP 502)"
        assert friendly_error_message(httpx.ConnectError("nope", request=req)) == (
            "Could not reach provider (connection error)"
        )

    async def test_onboarding_is_honest(self, client, app):
        resp = await client.get("/")
        assert resp.status_code == 200
        assert "Run a conference" in resp.text
        assert "no keys needed" in resp.text  # mock mode says so plainly
        assert "Gateway is not connected" in resp.text
        assert "starter templates are ready" in resp.text

    async def test_nav_links_present(self, client):
        resp = await client.get("/")
        assert 'class="app-nav"' in resp.text
        assert 'href="/templates"' in resp.text

    def test_css_responsive_blocks_present(self):
        css = (
            Path(__file__).resolve().parents[1]
            / "src" / "conference_engine" / "web" / "static" / "style.css"
        ).read_text(encoding="utf-8")
        assert "@media (min-width: 60rem)" in css
        assert ".session-workspace" in css
        assert ".takes-grid" in css
        assert ".setup-grid" in css
        assert "scrollbar-color" in css
        assert ".session-rail" in css
        # The Raw-toggle fallback must survive where :has() is unsupported.
        assert "@supports not selector(:has(*))" in css

    async def test_layout_toggle_buttons_render(self, client, app):
        sid = await _create_session(client)
        await client.post(f"/sessions/{sid}/round")
        page = await client.get(f"/sessions/{sid}")
        assert 'data-layout-choice="grid"' in page.text
        assert 'data-layout-choice="stack"' in page.text
        assert 'class="takes-grid"' in page.text


# --- §6 Slice B audit remediation regressions (SB-01 .. SB-13) --------------


class TestSliceBRemediation:
    async def test_sb01_template_never_send_prefilled_and_enforced(self, client, app):
        resp = await client.post("/templates", data={
            "id": "sec-tpl",
            "name": "Security Template",
            "context_mode": "1",
            "never_send": "TOP-SECRET-KEY\nre:\\bSSN-\\d{4}\\b",
            "never_redact": "Project Phoenix",
        })
        assert resp.status_code == 303
        form_page = await client.get("/sessions/new?template=sec-tpl")
        assert form_page.status_code == 200
        assert "TOP-SECRET-KEY" in form_page.text
        assert r"re:\bSSN-\d{4}\b" in form_page.text
        # Guards drawer opens automatically when a template carries guard rules.
        guards_section = form_page.text.split("Egress &amp; redaction guards")[0].rsplit("<details", 1)[1]
        assert " open>" in guards_section

        # Start a session using those prefilled rules and verify redaction in relay packet.
        sid = await _create_session(
            client,
            prompt="Discuss TOP-SECRET-KEY and SSN-1234.",
            relay_labels="Web Chat Alpha",
            never_send_patterns="TOP-SECRET-KEY\nre:\\bSSN-\\d{4}\\b",
        )
        await client.post(f"/sessions/{sid}/round")
        pkt = await client.get(f"/sessions/{sid}/relay/2/packet")
        assert pkt.status_code == 200
        assert "TOP-SECRET-KEY" not in pkt.text
        assert "SSN-1234" not in pkt.text

    def test_sb02_markdown_link_no_quadratic_redos(self):
        # 512 KB adversarial repeated "[a](" must complete in linear time (< 0.5s).
        payload = "[a](" * (128 * 1024)
        start = time.monotonic()
        out = str(render_markdown_safe(payload))
        elapsed = time.monotonic() - start
        assert elapsed < 0.5, f"Markdown render too slow: {elapsed:.3f}s"
        assert "<a " not in out

        # Trailing spaces in a heading line must also be O(N), not quadratic.
        heading_payload = "# " + (" " * 100_000) + "title"
        start2 = time.monotonic()
        out2 = str(render_markdown_safe(heading_payload))
        assert time.monotonic() - start2 < 0.5
        assert "<h4>title</h4>" in out2

    async def test_sb03_relay_paste_applies_identity_packs(self, tmp_path):
        cfg = _web_config(tmp_path, identity_packs=["example_prefixes"])
        application = create_app(cfg, skip_auth=True)
        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as c:
            sid = await _create_session(c, relay_labels="Web Chat Alpha", anonymity="on")
            await c.post(f"/sessions/{sid}/round")
            await _wait_for(lambda: _load(application, sid).rounds[-1].takes[0].run_state == "done")
            resp = await c.post(
                f"/sessions/{sid}/round/relay/2",
                data={"relay_content": "GRK: Real opinion here."},
            )
            assert resp.status_code == 303
            take = next(t for t in _load(application, sid).rounds[-1].takes if t.seat == 2)
            assert take.identity_redacted is True
            assert "GRK:" not in take.content
            assert "Real opinion here." in take.content

    async def test_sb04_relay_paste_blocked_after_wrap_or_summarize(self, client, app):
        # Wrap while awaiting_relay: cancels pending relay & blocks subsequent pastes.
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        await _wait_for(lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done")
        wrap_resp = await client.post(f"/sessions/{sid}/wrap")
        assert wrap_resp.status_code == 303

        wrapped = _load(app, sid)
        assert wrapped.status == SessionStatus.WRAPPED
        relay_take = next(t for t in wrapped.rounds[-1].takes if t.seat == 2)
        assert relay_take.run_state == "cancelled"
        assert relay_take.status == TakeStatus.FAILED

        post_wrap = await client.post(
            f"/sessions/{sid}/round/relay/2",
            data={"relay_content": "sneaky paste after wrap"},
        )
        assert post_wrap.status_code == 409
        assert "sneaky paste" not in next(
            t for t in _load(app, sid).rounds[-1].takes if t.seat == 2
        ).content

        page = await client.get(f"/sessions/{sid}")
        assert 'data-run-state="awaiting_relay"' not in page.text
        assert 'hx-trigger="every 2s"' not in page.text

        # Summarize while awaiting_relay: also cancels relay & refuses paste/skip.
        sid2 = await _create_session(client, relay_labels="Web Chat Beta")
        await client.post(f"/sessions/{sid2}/round")
        await _wait_for(lambda: _load(app, sid2).rounds[-1].takes[0].run_state == "done")
        sum_resp = await client.post(f"/sessions/{sid2}/summarize")
        assert sum_resp.status_code == 303
        assert _load(app, sid2).status == SessionStatus.SUMMARIZING
        post_sum = await client.post(
            f"/sessions/{sid2}/round/relay/2",
            data={"relay_action": "skip"},
        )
        assert post_sum.status_code == 409

    async def test_sb05_relay_only_waiting_disables_2s_poll_and_ui_js_guards_textarea(self, client, app):
        sid = await _create_session(client, relay_labels="Web Chat Alpha")
        await client.post(f"/sessions/{sid}/round")
        # Wait until the mock provider seat lands so ONLY the relay seat is awaiting_relay.
        assert await _wait_for(lambda: _load(app, sid).rounds[-1].takes[0].run_state == "done")
        page = await client.get(f"/sessions/{sid}")
        assert page.status_code == 200
        assert 'data-run-state="awaiting_relay"' in page.text
        assert 'hx-trigger="every 2s"' not in page.text
        assert 'http-equiv="refresh"' not in page.text

        # While a provider seat IS still queued/running, polling IS active...
        session = _load(app, sid)
        session.rounds[-1].takes[0].run_state = "running"
        session.rounds[-1].takes[0].status = TakeStatus.PENDING
        app.state.store.save(session)
        live_page = await client.get(f"/sessions/{sid}")
        assert 'hx-trigger="every 2s"' in live_page.text
        assert 'http-equiv="refresh"' in live_page.text

        # ...and ui.js defers ONLY GET .../live polls while allowing POST form swaps.
        ui_js_path = (
            Path(__file__).resolve().parents[1]
            / "src" / "conference_engine" / "web" / "static" / "ui.js"
        )
        ui_js = ui_js_path.read_text(encoding="utf-8")
        assert "htmx:beforeRequest" in ui_js
        assert "htmx:beforeOnLoad" in ui_js
        assert "'htmx:beforeSwap'" not in ui_js
        assert '"htmx:beforeSwap"' not in ui_js
        assert 'textarea[name="relay_content"]' in ui_js

        import json
        import shutil
        import subprocess
        node_bin = shutil.which("node")
        if node_bin:
            probe = r"""
const fs = require('fs');
const vm = require('vm');
const listeners = {};
const ta = { value: 'pasted relay answer' };
const bodyElt = { id: 'session-body' };
const formElt = { id: '' };
const doc = {
  activeElement: null,
  documentElement: { style: { setProperty() {} } },
  querySelector() { return null; },
  querySelectorAll(sel) {
    if (sel === '#session-body textarea[name="relay_content"]') return [ta];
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
const postDetail = { elt: formElt, requestConfig: { verb: 'post', path: '/s/conference/sessions/1/round/relay/2' }, pathInfo: { requestPath: '/s/conference/sessions/1/round/relay/2' }, shouldSwap: true };
const postSwapDetail = { elt: bodyElt, requestConfig: { verb: 'post', path: '/s/conference/sessions/1/round/relay/2' }, pathInfo: { requestPath: '/s/conference/sessions/1/round/relay/2' }, shouldSwap: true };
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
            out = subprocess.check_output([node_bin, "-e", probe, str(ui_js_path)], text=True)
            res = json.loads(out.strip())
            assert res == {
                "busyPollReq": True,
                "busyPollLoad": True,
                "busyFormReq": False,
                "busyFormLoad": False,
                "busyFormSwap": True,
                "idlePollReq": False,
                "idlePollLoad": False,
            }, res

    async def test_sb06_yaml_recursion_alias_bomb_and_bounds_refused(self, client, tmp_path, store):
        nested = ("[" * 2000) + ("]" * 2000)
        # Import endpoint returns 400 (never 500 RecursionError).
        resp = await client.post("/templates/import", data={"template_paste": nested})
        assert resp.status_code == 400
        # Form default_panel returns 400 (never 500 RecursionError).
        resp2 = await client.post("/templates", data={
            "id": "deep-panel", "name": "Deep", "default_panel": nested,
        })
        assert resp2.status_code == 400

        # YAML alias amplification bomb is rejected cleanly.
        alias_bomb = (
            "a: &a ['x', 'x', 'x', 'x']\n"
            "b: &b [*a, *a, *a, *a]\n"
            "id: alias-tpl\n"
            "name: Alias\n"
            "never_redact: *b\n"
        )
        with pytest.raises(TemplateError):
            parse_templates_payload(alias_bomb.encode("utf-8"))
        resp3 = await client.post("/templates/import", data={"template_paste": alias_bomb})
        assert resp3.status_code == 400

        # Malicious deeply-nested file in templates_dir does not crash sync_templates_from_dir.
        tdir = tmp_path / "bad_templates"
        tdir.mkdir()
        (tdir / "deep.yaml").write_text(nested, encoding="utf-8")
        (tdir / "deep.json").write_text(nested, encoding="utf-8")
        (tdir / "alias.yaml").write_text(alias_bomb, encoding="utf-8")
        assert sync_templates_from_dir(store, str(tdir)) == 0

        # Panel slot and rule count caps.
        with pytest.raises(TemplateError):
            validate_template_dict({
                "id": "too-many-slots", "name": "Too many",
                "default_panel": [{"role": "r", "preferred": ""}] * 21,
            })
        with pytest.raises(TemplateError):
            validate_template_dict({
                "id": "too-many-rules", "name": "Too many",
                "never_redact": ["x"] * 201,
            })

    def test_sb07_markdown_emphasis_does_not_corrupt_links(self):
        out1 = str(render_markdown_safe("[a](https://example.com/*x*)"))
        assert 'href="https://example.com/*x*"' in out1
        assert "<em>" not in out1

        out2 = str(render_markdown_safe("[a](https://a.com/*) [b](https://b.com/*)"))
        assert 'href="https://a.com/*"' in out2
        assert 'href="https://b.com/*"' in out2
        assert "<em>" not in out2

        out3 = str(render_markdown_safe("[a * b](https://a.com) [c * d](https://b.com)"))
        assert "<em>" not in out3
        assert ">a * b</a>" in out3 and ">c * d</a>" in out3

        # Emphasis INSIDE link display text still works cleanly.
        out4 = str(render_markdown_safe("[**bold** *em*](https://example.com)"))
        assert '<a href="https://example.com" target="_blank" rel="noopener noreferrer"><strong>bold</strong> <em>em</em></a>' in out4

    def test_sb08_markdown_crlf_tables_and_hr(self):
        md = "| a | b |\r\n|---|---|\r\n| 1 | 2 |\r\n\r\n---\r\n"
        segs = parse_markdown_segments(md)
        assert [s.kind for s in segs] == ["table", "hr"]
        out = str(render_markdown_safe(md))
        assert "<table>" in out and "<hr>" in out

    async def test_sb09_picker_prefs_validation_pruning_and_cap(self, client, app):
        # Malformed keys refused with 400.
        for bad in ("arbitrary-no-tilde", "panel~abc", "bad/path~surf", "hub~with space"):
            resp = await client.post("/picker-prefs", data={"pref_action": f"favorite:{bad}"})
            assert resp.status_code == 400, bad

        # Toggling off prunes (0,0) row from SQLite.
        await client.post("/picker-prefs", data={"pref_action": "favorite:hub~room-grk"})
        assert "hub~room-grk" in app.state.store.get_picker_prefs()
        await client.post("/picker-prefs", data={"pref_action": "favorite:hub~room-grk"})
        assert "hub~room-grk" not in app.state.store.get_picker_prefs()

        # Hard cap enforced on distinct stored keys.
        store = app.state.store
        for i in range(store.MAX_PICKER_PREFS):
            store.set_picker_pref(f"m{i}~surf", favorite=True)
        resp = await client.post("/picker-prefs", data={"pref_action": "favorite:extra~surf"})
        assert resp.status_code == 400
        # Existing key can still be toggled off (pruned).
        resp_off = await client.post("/picker-prefs", data={"pref_action": "favorite:m0~surf"})
        assert resp_off.status_code == 303
        assert "m0~surf" not in store.get_picker_prefs()

    async def test_sb10_reserved_template_ids_refused(self, client):
        for reserved in ("new", "import", "restore-starters", "export"):
            with pytest.raises(TemplateError):
                validate_template_dict({"id": reserved, "name": "Reserved"})
            resp = await client.post("/templates", data={"id": reserved, "name": "Reserved"})
            assert resp.status_code == 400, reserved

    async def test_sb11_duplicate_id_stays_within_64_chars(self, client, app):
        long_id = "a" * 64
        resp = await client.post("/templates", data={"id": long_id, "name": "Long"})
        assert resp.status_code == 303
        for _ in range(12):
            dup = await client.post(f"/templates/{long_id}/duplicate")
            assert dup.status_code == 303
        all_tpls = app.state.store.list_templates()
        for t in all_tpls:
            assert len(t.id) <= 64
            # Export + re-parse validates every duplicated slug.
            parsed = parse_templates_payload(export_template_yaml(t).encode("utf-8"))
            assert len(parsed) == 1 and parsed[0].id == t.id

    async def test_sb12_hidden_local_panel_seat_is_unchecked(self, client):
        await client.post("/picker-prefs", data={"pref_action": "hidden:panel~2"})
        page = await client.get("/sessions/new")
        assert "Hidden surfaces (1)" in page.text
        drawer = page.text.split("Hidden surfaces")[1].split("</details>")[0]
        seat2_tag = drawer.split('id="seat-2"')[1].split(">")[0]
        assert "checked" not in seat2_tag

    def test_sb13_non_string_guard_entries_rejected(self):
        for bad_val in (None, 123, True, {"a": 1}, ["nested"]):
            with pytest.raises(TemplateError):
                validate_template_dict({"id": "bad-ns", "name": "Bad", "never_send": [bad_val]})
            with pytest.raises(TemplateError):
                validate_template_dict({"id": "bad-nr", "name": "Bad", "never_redact": [bad_val]})
