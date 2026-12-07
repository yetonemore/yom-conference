"""The new-session panel is chosen in the form. Nothing is fixed in code."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.models import Expert
from conference_engine.web.app import create_app

_MACHINES = {
    "machines": [{
        "machine_id": "hub",
        "name": "Studio",
        "connected": True,
        "surfaces": [
            {"id": "room-grk", "label": "Grok", "kind": "grok", "live": True},
            {"id": "room-cld-opus", "label": "Opus", "kind": "claude", "live": False},
            {"id": "cld-opus", "label": "Plain", "kind": "claude", "live": True},
        ],
    }]
}


def _config(tmp_path, **overrides) -> EngineConfig:
    cfg = EngineConfig(
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "art"),
        resource_log_dir=str(tmp_path / "res"),
        provider_mode="mock",
        gateway_opt_in=True,
        max_experts=5,
        panel=[
            Expert(seat=1, alias="alpha-strategist", model="mock/test"),
            Expert(seat=2, alias="beta", model="mock/test"),
        ],
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _app(tmp_path, **overrides):
    app = create_app(_config(tmp_path, **overrides), skip_auth=True)
    app.state.machines_payload = _MACHINES
    return app


@pytest.mark.asyncio
async def test_picker_renders_gateway_surfaces_from_a_fake_listing(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/sessions/new")
    assert resp.status_code == 200
    assert "alpha-strategist" in resp.text
    assert 'name="selected_seats"' in resp.text
    assert "Studio · Grok · live" in resp.text
    assert "Studio · Opus · offline" in resp.text
    assert "Plain" not in resp.text
    assert "is-offline" in resp.text
    assert 'value="hub~room-cld-opus"' in resp.text
    offline = resp.text.split("hub~room-cld-opus")[0]
    assert "disabled" in offline[-180:]


@pytest.mark.asyncio
async def test_picker_refuses_more_than_five_seats(tmp_path):
    panel = [Expert(seat=i, alias=f"e{i}", model="mock/test") for i in range(1, 7)]
    app = _app(tmp_path, panel=panel, max_experts=5)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/sessions", data={
            "prompt": "too many",
            "anonymity": "on",
            "selected_seats": ["1", "2", "3", "4", "5", "6"],
        })
    assert resp.status_code == 400
    assert "max" in resp.text.lower()


@pytest.mark.asyncio
async def test_offline_surface_is_not_selectable(tmp_path):
    app = _app(tmp_path, provider_mode="live")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/sessions", data={
            "prompt": "offline seat",
            "anonymity": "on",
            "selected_seats": [],
            "gateway_pick": ["hub~room-cld-opus"],
        })
    assert resp.status_code == 400
    assert "offline" in resp.text.lower()


@pytest.mark.asyncio
async def test_chosen_gateway_seat_is_stored_on_the_session(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/sessions", data={
            "prompt": "store the seat",
            "anonymity": "on",
            "selected_seats": ["1"],
            "gateway_pick": ["hub~room-grk"],
            "timeout_hub~room-grk": "90",
        }, follow_redirects=False)
        assert resp.status_code == 303
        session_id = resp.headers["location"].rsplit("/", 1)[-1]
        session = app.state.store.load(session_id)
    kinds = [(e.kind, e.options.get("surface_id"), e.options.get("timeout_s")) for e in session.experts]
    assert ("model", None, None) in kinds or any(e.kind == "model" and e.seat == 1 for e in session.experts)
    gateway = next(e for e in session.experts if e.kind == "gateway")
    assert gateway.options["machine_id"] == "hub"
    assert gateway.options["surface_id"] == "room-grk"
    assert gateway.options["timeout_s"] == 90
    assert gateway.options["send_room"] is False


@pytest.mark.asyncio
async def test_example_config_offers_no_panel_for_a_live_session(tmp_path):
    app = _app(
        tmp_path,
        provider_mode="live",
        loaded_example_config=True,
        gateway_opt_in=False,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        form = await client.get("/sessions/new")
        assert "example config" in form.text.lower()
        assert "alpha-strategist" not in form.text
        created = await client.post("/sessions", data={
            "prompt": "do not use the example",
            "anonymity": "on",
            "selected_seats": ["1"],
        })
    assert created.status_code == 400
    assert "example" in created.text.lower()
