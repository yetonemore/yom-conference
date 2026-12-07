"""Home Wi-Fi and Tailscale reachability.

Plain HTTP on the LAN does not set Secure. A trusted TLS proxy does.
Sessions and unlock codes live in SQLite as hashes. A restart keeps the sign-in.
"""

from __future__ import annotations

import hashlib
import logging
import time
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.cli import _cmd_serve, _cmd_unlock_link
from conference_engine.config import EngineConfig, access_token_is_weak, load_config
from conference_engine.web.app import _SecretRedactingFilter, create_app, hash_secret

LAN = "http://203.0.113.20:8080"
TAIL = "https://conference.example.com:8793"
TOKEN = "lan-access-token-0123456789"


def _config(tmp_path, **overrides) -> EngineConfig:
    cfg = EngineConfig(
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "art"),
        resource_log_dir=str(tmp_path / "res"),
        auth_token=TOKEN,
        provider_mode="mock",
        trusted_proxies=["127.0.0.1"],
        base_urls=[LAN, TAIL],
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _app(tmp_path, **overrides):
    return create_app(_config(tmp_path, **overrides), skip_auth=False)


def _flags(header: str) -> set[str]:
    return {part.strip().lower() for part in header.split(";")[1:]}


def _session_id(header: str) -> str:
    first = header.split(";", 1)[0]
    return first.split("=", 1)[1]


@pytest.mark.asyncio
async def test_lan_cookie_is_not_secure_and_origin_is_accepted(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("203.0.113.50", 50000))
    origin = {"Origin": LAN}
    async with AsyncClient(transport=transport, base_url=LAN) as client:
        opened = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers={**origin, "X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )
        assert opened.status_code == 303
        cookie = opened.headers["set-cookie"]
        flags = _flags(cookie)
        assert "httponly" in flags
        assert "samesite=lax" in flags
        assert "secure" not in flags
        made = await client.post(
            "/sessions",
            data={"prompt": "from home Wi-Fi"},
            headers=origin,
            follow_redirects=False,
        )
    assert made.status_code == 303
    assert made.headers["location"].startswith("/sessions/")


@pytest.mark.asyncio
async def test_tailnet_proxy_sets_secure_and_accepts_that_origin(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))
    headers = {
        "Origin": TAIL,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "conference.example.com:8793",
        "X-Forwarded-For": "198.51.100.2",
    }
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, headers=headers, follow_redirects=False
        )
        assert opened.status_code == 303
        cookie = opened.headers["set-cookie"]
        assert "secure" in _flags(cookie)
        sid = _session_id(cookie)
        client.cookies.clear()
        made = await client.post(
            "/sessions",
            data={"prompt": "from the tailnet"},
            headers={**headers, "Cookie": f"cc_session={sid}"},
            follow_redirects=False,
        )
    assert made.status_code == 303


@pytest.mark.asyncio
async def test_untrusted_client_cannot_borrow_the_tailnet_origin(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("203.0.113.50", 50000))
    async with AsyncClient(transport=transport, base_url=LAN) as client:
        refused = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers={
                "Origin": TAIL,
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "conference.example.com:8793",
                "X-Forwarded-For": "198.51.100.2",
            },
            follow_redirects=False,
        )
    assert refused.status_code == 403
    assert "set-cookie" not in refused.headers


@pytest.mark.asyncio
async def test_https_public_url_does_not_secure_a_plain_lan_cookie(tmp_path):
    app = _app(
        tmp_path,
        public_url=TAIL,
        tls_certfile="/etc/ssl/cert.pem",
        tls_keyfile="/etc/ssl/key.pem",
    )
    transport = ASGITransport(app=app, client=("203.0.113.50", 50000))
    async with AsyncClient(transport=transport, base_url=LAN) as client:
        opened = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers={"Origin": LAN, "X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )
    assert opened.status_code == 303
    assert "secure" not in _flags(opened.headers["set-cookie"])


@pytest.mark.asyncio
async def test_session_survives_a_new_process(tmp_path):
    first = _app(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=first), base_url="http://test") as client:
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, follow_redirects=False
        )
        sid = _session_id(opened.headers["set-cookie"])
    second = _app(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=second), base_url="http://test") as client:
        client.cookies.set("cc_session", sid)
        home = await client.get("/")
    assert home.status_code == 200
    stored = [
        row[0]
        for row in second.state.store._conn.execute("SELECT id_hash FROM auth_sessions")
    ]
    assert sid not in stored
    assert hash_secret(sid) in stored


@pytest.mark.asyncio
async def test_session_expiry_is_configurable_and_cleans_rows(tmp_path):
    app = _app(tmp_path, session_ttl_s=120)
    gate = app.state.auth_gate
    gate._now = lambda: 1_700_000_000.0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, follow_redirects=False
        )
        assert "max-age=120" in opened.headers["set-cookie"].lower()
        sid = _session_id(opened.headers["set-cookie"])
        app.state.store._conn.execute(
            "INSERT INTO auth_sessions (id_hash, expires_at) VALUES (?, ?)",
            ("dead-row", 1_700_000_000.0 - 5),
        )
        app.state.store._conn.commit()
        home = await client.get("/")
        assert home.status_code == 200
        left = [
            row[0]
            for row in app.state.store._conn.execute("SELECT id_hash FROM auth_sessions")
        ]
        assert "dead-row" not in left
        gate._now = lambda: 1_700_000_000.0 + 121
        client.cookies.set("cc_session", sid)
        expired = await client.get("/")
    assert expired.status_code == 401
    left = [
        row[0]
        for row in app.state.store._conn.execute("SELECT id_hash FROM auth_sessions")
    ]
    assert hash_secret(sid) not in left


def _served_app(monkeypatch, tmp_path, **overrides):
    """The ASGI app ``conference serve`` would run, including uvicorn's stack.

    ``proxy_headers`` stays off, so ``FORWARDED_ALLOW_IPS`` cannot widen trust.
    """
    import uvicorn
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    captured = {}

    def fake_run(app, **kwargs):
        captured["app"] = app
        captured["kwargs"] = dict(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    _cmd_serve(
        SimpleNamespace(host="127.0.0.1", port=8080, reload=False),
        _config(tmp_path, **overrides),
    )
    kwargs = captured["kwargs"]
    assert kwargs["proxy_headers"] is False
    assert "forwarded_allow_ips" not in kwargs
    built = uvicorn.Config(captured["app"], log_config=None, **kwargs)
    built.load()
    assert not isinstance(built.loaded_app, ProxyHeadersMiddleware)
    return built.loaded_app


@pytest.mark.asyncio
async def test_no_trusted_proxies_ignore_forged_forwarded_proto(monkeypatch, tmp_path):
    app = _served_app(monkeypatch, tmp_path, trusted_proxies=[])
    transport = ASGITransport(app=app, client=("127.0.0.1", 50000))
    origin = "http://127.0.0.1:8080"
    async with AsyncClient(transport=transport, base_url=origin) as client:
        opened = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers={
                "Origin": origin,
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "conference.example.com:8793",
                "X-Forwarded-For": "198.51.100.2",
            },
            follow_redirects=False,
        )
        borrowed = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers={
                "Origin": TAIL,
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "conference.example.com:8793",
                "X-Forwarded-For": "198.51.100.2",
            },
            follow_redirects=False,
        )
    assert opened.status_code == 303
    assert "secure" not in _flags(opened.headers["set-cookie"])
    assert borrowed.status_code == 403
    assert "set-cookie" not in borrowed.headers


@pytest.mark.asyncio
async def test_trusted_caddy_preserves_host_and_accepts_the_tailnet_origin(
    monkeypatch, tmp_path
):
    """Caddy keeps Host, terminates TLS, and names the phone in X-Forwarded-For."""
    app = _served_app(monkeypatch, tmp_path)
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))
    headers = {
        "Origin": TAIL,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "conference.example.com:8793",
        "X-Forwarded-For": "198.51.100.2",
    }
    async with AsyncClient(
        transport=transport, base_url="http://conference.example.com:8793"
    ) as client:
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, headers=headers, follow_redirects=False
        )
        assert opened.status_code == 303
        cookie = opened.headers["set-cookie"]
        assert "secure" in _flags(cookie)
        sid = _session_id(cookie)
        client.cookies.clear()
        made = await client.post(
            "/sessions",
            data={"prompt": "from the tailnet, host preserved"},
            headers={**headers, "Cookie": f"cc_session={sid}"},
            follow_redirects=False,
        )
    assert made.status_code == 303


@pytest.mark.asyncio
async def test_forwarded_allow_ips_star_does_not_change_trust(monkeypatch, tmp_path):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    app = _served_app(monkeypatch, tmp_path)
    lan = ASGITransport(app=app, client=("203.0.113.50", 50000))
    forged = {
        "Origin": LAN,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "conference.example.com:8793",
        "X-Forwarded-For": "198.51.100.2",
    }
    async with AsyncClient(transport=lan, base_url=LAN) as client:
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, headers=forged, follow_redirects=False
        )
    assert opened.status_code == 303
    assert "secure" not in _flags(opened.headers["set-cookie"])

    proxy = ASGITransport(app=app, client=("127.0.0.1", 443))
    trusted = {
        "Origin": TAIL,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "conference.example.com:8793",
        "X-Forwarded-For": "198.51.100.2",
    }
    async with AsyncClient(transport=proxy, base_url="http://127.0.0.1:8080") as client:
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, headers=trusted, follow_redirects=False
        )
    assert opened.status_code == 303
    assert "secure" in _flags(opened.headers["set-cookie"])


@pytest.mark.asyncio
async def test_rate_limit_uses_forwarded_for_only_from_a_trusted_proxy(tmp_path):
    app = _app(tmp_path)
    gate = app.state.auth_gate
    gate.attempt_limit = 2
    clock = {"t": 3_000.0}
    gate._now = lambda: clock["t"]
    proxy = ASGITransport(app=app, client=("127.0.0.1", 443))
    phone_a = {
        "Origin": "http://127.0.0.1:8080",
        "X-Forwarded-For": "198.51.100.2",
    }
    phone_b = {
        "Origin": "http://127.0.0.1:8080",
        "X-Forwarded-For": "198.51.100.3",
    }
    async with AsyncClient(transport=proxy, base_url="http://127.0.0.1:8080") as client:
        first = await client.post(
            "/unlock", data={"token": "nope"}, headers=phone_a, follow_redirects=False
        )
        second = await client.post(
            "/unlock", data={"token": "nope"}, headers=phone_a, follow_redirects=False
        )
        blocked = await client.post(
            "/unlock", data={"token": "nope"}, headers=phone_a, follow_redirects=False
        )
        other = await client.post(
            "/unlock", data={"token": "nope"}, headers=phone_b, follow_redirects=False
        )
        assert first.status_code == 401
        assert second.status_code == 401
        assert blocked.status_code == 429
        assert other.status_code == 401

    lan = ASGITransport(app=app, client=("203.0.113.50", 9))
    async with AsyncClient(transport=lan, base_url=LAN) as client:
        spoofed = await client.post(
            "/unlock",
            data={"token": "nope"},
            headers={"Origin": LAN, "X-Forwarded-For": "198.51.100.2"},
            follow_redirects=False,
        )
        again = await client.post(
            "/unlock",
            data={"token": "nope"},
            headers={"Origin": LAN, "X-Forwarded-For": "203.0.113.9"},
            follow_redirects=False,
        )
        still = await client.post(
            "/unlock",
            data={"token": "nope"},
            headers={"Origin": LAN, "X-Forwarded-For": "203.0.113.10"},
            follow_redirects=False,
        )
    assert spoofed.status_code == 401
    assert again.status_code == 401
    assert still.status_code == 429


def test_host_zero_is_not_loopback_and_a_weak_token_exits(monkeypatch, tmp_path):
    from conference_engine.cli import _is_loopback_host

    assert _is_loopback_host("0") is False
    assert _is_loopback_host("127.0.0.1") is True

    def fail_run(*_args, **_kwargs):
        raise AssertionError("uvicorn must not start")

    monkeypatch.setattr("uvicorn.run", fail_run)
    weak = _config(tmp_path, auth_token="change-me", host="0")
    with pytest.raises(SystemExit) as raised:
        _cmd_serve(SimpleNamespace(host="0", port=8080, reload=False), weak)
    assert raised.value.code == 2

    captured = {}

    def ok_run(*_args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("uvicorn.run", ok_run)
    strong = _config(tmp_path, auth_token="y" * 24, host="0")
    _cmd_serve(SimpleNamespace(host="0", port=8080, reload=False), strong)
    assert captured["host"] == "0"
    assert captured["proxy_headers"] is False


def test_whitespace_around_a_short_token_is_still_weak(monkeypatch, tmp_path):
    padded_default = "change-me" + (" " * 20)
    padded_short = "  " + ("n" * 23) + "\n"
    assert len(padded_default) >= 24
    assert len(padded_short.strip()) < 24
    assert access_token_is_weak(padded_default)
    assert access_token_is_weak(padded_short)
    assert not access_token_is_weak("  " + ("y" * 24) + " ")

    def _fail_run(*_args, **_kwargs):
        raise AssertionError("uvicorn must not start")

    monkeypatch.setattr("uvicorn.run", _fail_run)
    config = _config(tmp_path, auth_token=padded_default, host="0.0.0.0")
    args = SimpleNamespace(host="0.0.0.0", port=8080, reload=False)
    with pytest.raises(SystemExit) as raised:
        _cmd_serve(args, config)
    assert raised.value.code == 2


def test_short_token_refused_on_non_loopback_bind(monkeypatch, tmp_path):
    def _fail_run(*_args, **_kwargs):
        raise AssertionError("uvicorn must not start")

    monkeypatch.setattr("uvicorn.run", _fail_run)
    config = _config(tmp_path, auth_token="x" * 23, host="0.0.0.0")
    args = SimpleNamespace(host="0.0.0.0", port=8080, reload=False)
    with pytest.raises(SystemExit) as raised:
        _cmd_serve(args, config)
    assert raised.value.code == 2


def test_twenty_four_character_token_allows_non_loopback_bind(monkeypatch, tmp_path):
    started = {"ok": False}

    def fake_run(*_args, **_kwargs):
        started["ok"] = True

    monkeypatch.setattr("uvicorn.run", fake_run)
    config = _config(tmp_path, auth_token="y" * 24, host="0.0.0.0")
    args = SimpleNamespace(host="0.0.0.0", port=8080, reload=False)
    _cmd_serve(args, config)
    assert started["ok"] is True


def test_host_comes_from_yaml_and_env_overrides_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in (
        "CONFERENCE_HOST",
        "CONFERENCE_PORT",
        "CONFERENCE_BASE_URLS",
        "CONFERENCE_TRUSTED_PROXIES",
        "CONFERENCE_SESSION_TTL_S",
        "CONFERENCE_AUTH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    target = tmp_path / "config.yaml"
    target.write_text(
        "server:\n"
        "  host: 0.0.0.0\n"
        "  port: 8793\n"
        "  session_ttl_s: 90\n"
        "  trusted_proxies: ['127.0.0.1']\n"
        "  base_urls:\n"
        "    - http://203.0.113.10:8793\n"
        "    - https://conference.example.com:8793\n",
        encoding="utf-8",
    )
    loaded = load_config(str(target))
    assert loaded.host == "0.0.0.0"
    assert loaded.port == 8793
    assert loaded.session_ttl_s == 90
    assert loaded.base_urls == [
        "http://203.0.113.10:8793",
        "https://conference.example.com:8793",
    ]
    monkeypatch.setenv("CONFERENCE_HOST", "203.0.113.8")
    assert load_config(str(target)).host == "203.0.113.8"


@pytest.mark.asyncio
async def test_unlock_link_is_single_use_post_only(tmp_path):
    app = _app(tmp_path)
    code = app.state.auth_gate.mint_code(ttl=600)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=LAN) as client:
        shown = await client.get(f"/?code={code}")
        assert shown.status_code == 401
        assert "Unlock this device" in shown.text
        assert f'value="{code}"' in shown.text
        query_only = await client.post(
            f"/unlock?code={code}", data={"token": ""}, follow_redirects=False
        )
        assert query_only.status_code == 401
        opened = await client.post("/unlock", data={"code": code}, follow_redirects=False)
        assert opened.status_code == 303
        again = await client.post("/unlock", data={"code": code}, follow_redirects=False)
    assert again.status_code == 401
    assert "already been used" in again.text
    assert code not in again.text


@pytest.mark.asyncio
async def test_unlock_attempts_are_rate_limited(tmp_path):
    app = _app(tmp_path)
    gate = app.state.auth_gate
    gate.attempt_limit = 2
    clock = {"t": 1_000.0}
    gate._now = lambda: clock["t"]
    transport = ASGITransport(app=app, client=("203.0.113.50", 9))
    headers = {"Origin": LAN}
    async with AsyncClient(transport=transport, base_url=LAN) as client:
        first = await client.post(
            "/unlock", data={"token": "nope"}, headers=headers, follow_redirects=False
        )
        second = await client.post(
            "/unlock", data={"token": "nope"}, headers=headers, follow_redirects=False
        )
        blocked = await client.post(
            "/unlock", data={"token": TOKEN}, headers=headers, follow_redirects=False
        )
        assert first.status_code == 401
        assert second.status_code == 401
        assert blocked.status_code == 429
        assert "Too many unlock attempts" in blocked.text
        assert TOKEN not in blocked.text
        clock["t"] = 1_061.0
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, headers=headers, follow_redirects=False
        )
    assert opened.status_code == 303


@pytest.mark.asyncio
async def test_unlock_code_lookups_are_rate_limited(tmp_path):
    app = _app(tmp_path)
    gate = app.state.auth_gate
    gate.attempt_limit = 2
    clock = {"t": 2_000.0}
    gate._now = lambda: clock["t"]
    code = gate.mint_code(ttl=600)
    transport = ASGITransport(app=app, client=("203.0.113.51", 9))
    async with AsyncClient(transport=transport, base_url=LAN) as client:
        first = await client.get(f"/?code={code}")
        second = await client.get(f"/?code={code}")
        blocked = await client.get(f"/?code={code}")
        plain = await client.get("/")
        posted = await client.post(
            "/unlock", data={"code": code}, follow_redirects=False
        )
        assert first.status_code == 401
        assert "Unlock this device" in first.text
        assert second.status_code == 401
        assert blocked.status_code == 429
        assert "Too many unlock attempts" in blocked.text
        assert code not in blocked.text
        assert plain.status_code == 401
        assert "Enter access token" in plain.text
        assert posted.status_code == 429
        clock["t"] = 2_061.0
        shown = await client.get(f"/?code={code}")
    assert shown.status_code == 401
    assert "Unlock this device" in shown.text
    assert f'value="{code}"' in shown.text


@pytest.mark.asyncio
async def test_unlock_link_expiry_shows_a_plain_message(tmp_path):
    app = _app(tmp_path)
    gate = app.state.auth_gate
    gate._now = lambda: 1_700_000_000.0
    code = gate.mint_code(ttl=600)
    gate._now = lambda: 1_700_000_000.0 + 601
    async with AsyncClient(transport=ASGITransport(app=app), base_url=LAN) as client:
        shown = await client.get(f"/?code={code}")
        posted = await client.post("/unlock", data={"code": code}, follow_redirects=False)
    assert "expired" in shown.text.lower()
    assert "Unlock this device" not in shown.text
    assert code not in shown.text
    assert posted.status_code == 401
    assert code not in posted.text


def test_unlock_link_ttl_default_max_and_logs(tmp_path, capsys, caplog):
    caplog.set_level(logging.INFO, logger="conference_engine.auth")
    config = _config(tmp_path)
    db = tmp_path / "sessions" / "conference.db"

    with pytest.raises(SystemExit) as too_long:
        _cmd_unlock_link(SimpleNamespace(ttl=901, db=str(db)), config)
    assert too_long.value.code == 2
    assert not db.exists()

    _cmd_unlock_link(SimpleNamespace(ttl=600, db=str(db)), config)
    lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines[0].startswith(f"{LAN}/?code=")
    assert lines[1].startswith(f"{TAIL}/?code=")
    code = lines[0].split("code=", 1)[1]
    assert code in lines[1]
    assert code not in caplog.text
    assert TOKEN not in caplog.text
    assert "unlock link minted, expires" in caplog.text
    row = app_row(db)
    assert row[0] == hash_secret(code)
    assert code not in row[0]
    assert row[1] == 0
    assert abs(row[2] - (time.time() + 600)) < 5

    caplog.clear()
    _cmd_unlock_link(SimpleNamespace(ttl=900, db=str(db)), config)
    longer = [line.strip() for line in capsys.readouterr().out.splitlines() if "code=" in line]
    long_code = longer[-1].split("code=", 1)[1]
    assert long_code not in caplog.text
    ages = [
        item[0]
        for item in __import__("sqlite3").connect(db).execute(
            "SELECT expires_at FROM unlock_codes WHERE code_hash = ?",
            (hash_secret(long_code),),
        )
    ]
    assert abs(ages[0] - (time.time() + 900)) < 5


def test_unlock_link_log_filter_redacts_a_query_string(caplog):
    caplog.set_level(logging.INFO, logger="conference_engine.auth")
    logging.getLogger("conference_engine.auth").info(
        "GET /?code=supersecret-code&token=supersecret-token"
    )
    assert "supersecret-code" not in caplog.text
    assert "supersecret-token" not in caplog.text
    assert "code=[redacted]" in caplog.text
    assert "token=[redacted]" in caplog.text


def test_uvicorn_access_formatter_redacts_code_and_token():
    """The real access formatter unpacks a 5-tuple. Empty args used to crash it."""
    from uvicorn.logging import AccessFormatter

    access = logging.getLogger("uvicorn.access")
    assert any(isinstance(item, _SecretRedactingFilter) for item in access.filters)
    formatter = AccessFormatter(
        '%(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )

    def formatted(path: str) -> str:
        record = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("203.0.113.9:4400", "GET", path, "1.1", 401),
            exc_info=None,
        )
        assert access.filter(record) is True
        assert isinstance(record.args, tuple) and len(record.args) == 5
        return formatter.format(record)

    code_line = formatted("/?code=supersecret-code")
    token_line = formatted("/?token=supersecret-token")
    assert "supersecret-code" not in code_line
    assert "code=[redacted]" in code_line
    assert "supersecret-token" not in token_line
    assert "token=[redacted]" in token_line
    assert "401" in code_line
    assert "401" in token_line


def app_row(db):
    import sqlite3

    return sqlite3.connect(db).execute(
        "SELECT code_hash, used, expires_at FROM unlock_codes"
    ).fetchone()
