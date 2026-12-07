"""Sign-in hardening. The token never travels in a URL or a cookie."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.web.app import create_app


def _app(tmp_path, token: str = "real-secret"):
    cfg = EngineConfig(
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "art"),
        resource_log_dir=str(tmp_path / "res"),
        auth_token=token,
        provider_mode="mock",
    )
    return create_app(cfg, skip_auth=False)


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_get_with_token_refused(tmp_path):
    app = _app(tmp_path)
    async with _client(app) as client:
        resp = await client.get("/?token=real-secret", follow_redirects=False)
    assert resp.status_code == 401
    assert "cc_session" not in resp.headers.get("set-cookie", "")
    assert "real-secret" not in resp.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_post_unlock_works_and_cookie_has_no_secret(tmp_path):
    app = _app(tmp_path)
    async with _client(app) as client:
        resp = await client.post(
            "/unlock", data={"token": "real-secret"}, follow_redirects=False
        )
        assert resp.status_code == 303
        cookie = resp.headers.get("set-cookie", "")
        assert "cc_session=" in cookie
        assert "real-secret" not in cookie
        assert "HttpOnly" in cookie
        assert "samesite=lax" in cookie.lower()
        home = await client.get("/")
        assert home.status_code == 200
        # A cookie that is the raw token must not count as a session.
        client.cookies.clear()
        client.cookies.set("cc_session", "real-secret")
        refused = await client.get("/")
        assert refused.status_code == 401


@pytest.mark.asyncio
async def test_one_time_code_single_use(tmp_path):
    app = _app(tmp_path)
    code = app.state.auth_gate.mint_code()
    async with _client(app) as first:
        opened = await first.post("/unlock", data={"code": code}, follow_redirects=False)
        assert opened.status_code == 303
        assert code not in opened.headers.get("set-cookie", "")
    async with _client(app) as second:
        again = await second.post("/unlock", data={"code": code}, follow_redirects=False)
        assert again.status_code == 401


@pytest.mark.asyncio
async def test_one_time_code_expires(tmp_path):
    app = _app(tmp_path)
    gate = app.state.auth_gate
    code = gate.mint_code()
    opened_at = time.time()
    gate._now = lambda: opened_at + 61
    async with _client(app) as client:
        resp = await client.post("/unlock", data={"code": code}, follow_redirects=False)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_code_does_not_consume(tmp_path):
    app = _app(tmp_path)
    code = app.state.auth_gate.mint_code()
    async with _client(app) as client:
        shown = await client.get(f"/?code={code}")
        assert shown.status_code == 401
        assert f'value="{code}"' in shown.text
        opened = await client.post("/unlock", data={"code": code}, follow_redirects=False)
        assert opened.status_code == 303


@pytest.mark.asyncio
async def test_cross_origin_post_refused(tmp_path):
    app = _app(tmp_path)
    async with _client(app) as client:
        resp = await client.post(
            "/unlock",
            data={"token": "real-secret"},
            headers={"Origin": "https://evil.example", "Host": "test"},
            follow_redirects=False,
        )
    assert resp.status_code == 403
    assert "cross-origin refused" in resp.text


def test_non_loopback_bind_refused_with_default_token(monkeypatch):
    from conference_engine.cli import _cmd_serve

    def _fail_run(*_args, **_kwargs):
        raise AssertionError("uvicorn must not start")

    monkeypatch.setattr("uvicorn.run", _fail_run)
    config = EngineConfig(auth_token="change-me", host="0.0.0.0", port=8080)
    args = SimpleNamespace(host="0.0.0.0", port=8080, reload=False)
    with pytest.raises(SystemExit) as raised:
        _cmd_serve(args, config)
    assert raised.value.code == 2
