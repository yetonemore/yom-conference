"""Front-door gateway: X-Forwarded-Prefix + X-YOM-Owner-Assertion."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.web.app import create_app
from conference_engine.web.gateway_front import (
    ASSERTION_HEADER,
    CLOCK_SKEW_S,
    TEST_VECTOR_PAYLOAD,
    TEST_VECTOR_SECRET,
    TEST_VECTOR_TOKEN,
    NonceCache,
    b64url_encode,
    join_prefix,
    mint_owner_assertion,
    normalize_prefix,
    verify_owner_assertion,
)

SECRET = "gateway-front-secret-0123456789ab"
TOKEN = "conference-unlock-token-0123456789"
PREFIX = "/s/conference"
GW_ORIGIN = "https://gateway.example.com"


def _config(tmp_path, **overrides) -> EngineConfig:
    cfg = EngineConfig(
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "art"),
        resource_log_dir=str(tmp_path / "res"),
        auth_token=TOKEN,
        provider_mode="mock",
        trusted_proxies=["127.0.0.1", "::1"],
        gateway_assertion_secret=SECRET,
        gateway_public_origin=GW_ORIGIN,
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _app(tmp_path, **overrides):
    return create_app(_config(tmp_path, **overrides), skip_auth=False)


def _trusted_headers(**extra):
    headers = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "gateway.example.com",
        "X-Forwarded-Prefix": PREFIX,
        "Origin": GW_ORIGIN,
    }
    headers.update(extra)
    return headers


def _signed(claims: dict, secret: str = SECRET) -> str:
    """Sign arbitrary claims the way the contract says, without mint's int coercion."""
    payload = json.dumps(claims, separators=(",", ":"), sort_keys=False).encode("utf-8")
    payload_b64 = b64url_encode(payload)
    signing_input = f"v1.{payload_b64}"
    sig = b64url_encode(
        hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    )
    return f"{signing_input}.{sig}"


@pytest.mark.asyncio
async def test_doc_test_vector_verifies_and_rejects_replay():
    nonces = NonceCache()
    claims = verify_owner_assertion(
        TEST_VECTOR_TOKEN,
        secret=TEST_VECTOR_SECRET,
        now=1_700_000_030,
        nonces=nonces,
    )
    assert claims is not None
    assert claims.sub == "owner@example.com"
    assert claims.aud == "conference"
    # Payload bytes in the doc match the compact JSON used for the vector.
    assert TEST_VECTOR_PAYLOAD.startswith('{"sub":"owner@example.com"')
    replay = verify_owner_assertion(
        TEST_VECTOR_TOKEN,
        secret=TEST_VECTOR_SECRET,
        now=1_700_000_030,
        nonces=nonces,
    )
    assert replay is None


def test_normalize_prefix_rejects_unsafe_values():
    assert normalize_prefix("/s/conference") == "/s/conference"
    assert normalize_prefix("/s/conference/") == "/s/conference"
    assert normalize_prefix("") is None
    assert normalize_prefix("s/conference") is None
    assert normalize_prefix("/s/../etc") is None
    assert normalize_prefix("https://evil.example/s") is None
    assert join_prefix("/s/conference", "/static/x") == "/s/conference/static/x"
    assert join_prefix("", "/static/x") == "/static/x"


@pytest.mark.asyncio
async def test_forged_prefix_from_untrusted_peer_ignored(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("203.0.113.50", 50000))
    async with AsyncClient(transport=transport, base_url="http://203.0.113.20:8080") as client:
        opened = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers={
                "Origin": "http://203.0.113.20:8080",
                "X-Forwarded-Prefix": PREFIX,
            },
            follow_redirects=False,
        )
        assert opened.status_code == 303
        assert opened.headers["location"] == "/"
        sid = opened.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        home = await client.get(
            "/",
            headers={
                "Cookie": f"cc_session={sid}",
                "X-Forwarded-Prefix": PREFIX,
            },
        )
    assert home.status_code == 200
    assert 'href="/sessions/new"' in home.text
    assert PREFIX not in home.text
    assert 'href="/static/style.css"' in home.text


@pytest.mark.asyncio
async def test_trusted_peer_rewrites_static_sessions_htmx_and_location(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))
    headers = _trusted_headers()
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        opened = await client.post(
            "/unlock",
            data={"token": TOKEN},
            headers=headers,
            follow_redirects=False,
        )
        assert opened.status_code == 303
        assert opened.headers["location"] == f"{PREFIX}/"
        cookie = opened.headers["set-cookie"]
        assert f"path={PREFIX}" in cookie.lower() or f"Path={PREFIX}" in cookie
        sid = cookie.split(";", 1)[0].split("=", 1)[1]
        home = await client.get(
            "/",
            headers={**headers, "Cookie": f"cc_session={sid}"},
        )
        assert home.status_code == 200
        assert f'href="{PREFIX}/sessions/new"' in home.text
        assert f'href="{PREFIX}/static/style.css"' in home.text
        created = await client.post(
            "/sessions",
            data={"prompt": "gateway prefix check"},
            headers={**headers, "Cookie": f"cc_session={sid}"},
            follow_redirects=False,
        )
        assert created.status_code == 303
        location = created.headers["location"]
        assert location.startswith(f"{PREFIX}/sessions/")
        session_id = location.rsplit("/", 1)[-1]
        view = await client.get(
            f"/sessions/{session_id}",
            headers={**headers, "Cookie": f"cc_session={sid}"},
        )
    assert view.status_code == 200
    assert f'hx-post="{PREFIX}/sessions/{session_id}/round"' in view.text
    assert f'action="{PREFIX}/sessions/{session_id}/round"' in view.text


@pytest.mark.asyncio
async def test_valid_assertion_serves_room_with_no_cookie(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))

    def owner_headers():
        # Gateway mints a fresh single-use assertion on every upstream hop.
        return _trusted_headers(
            **{
                ASSERTION_HEADER: mint_owner_assertion(
                    secret=SECRET, sub="owner@example.com"
                )
            }
        )

    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        home = await client.get("/", headers=owner_headers())
        assert home.status_code == 200
        assert "Enter access token" not in home.text
        assert f'href="{PREFIX}/sessions/new"' in home.text
        assert "set-cookie" not in {k.lower() for k in home.headers.keys()}
        # No cc_session was required.
        assert "cc_session" not in home.headers.get("set-cookie", "")
        created = await client.post(
            "/sessions",
            data={"prompt": "assertion opens the room"},
            headers=owner_headers(),
            follow_redirects=False,
        )
    assert created.status_code == 303
    assert created.headers["location"].startswith(f"{PREFIX}/sessions/")


@pytest.mark.asyncio
async def test_expired_wrong_aud_bad_sig_replay_fall_back_to_unlock(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))

    async def unlock_page(extra_headers):
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            return await client.get("/", headers=_trusted_headers(**extra_headers))

    expired = mint_owner_assertion(
        secret=SECRET, sub="owner@example.com", now=time.time() - 120, ttl_s=30
    )
    resp = await unlock_page({ASSERTION_HEADER: expired})
    assert resp.status_code == 401
    assert "Enter access token" in resp.text

    wrong_aud = mint_owner_assertion(
        secret=SECRET, sub="owner@example.com", aud="control-room"
    )
    resp = await unlock_page({ASSERTION_HEADER: wrong_aud})
    assert resp.status_code == 401

    bad_sig = mint_owner_assertion(secret=SECRET, sub="owner@example.com") + "x"
    resp = await unlock_page({ASSERTION_HEADER: bad_sig})
    assert resp.status_code == 401

    good = mint_owner_assertion(secret=SECRET, sub="owner@example.com", nonce="replay-me-1")
    first = await unlock_page({ASSERTION_HEADER: good})
    assert first.status_code == 200
    assert "Enter access token" not in first.text
    second = await unlock_page({ASSERTION_HEADER: good})
    assert second.status_code == 401
    assert "Enter access token" in second.text


@pytest.mark.asyncio
async def test_assertion_from_untrusted_peer_ignored(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("203.0.113.50", 50000))
    assertion = mint_owner_assertion(secret=SECRET, sub="owner@example.com")
    async with AsyncClient(transport=transport, base_url="http://203.0.113.20:8080") as client:
        resp = await client.get(
            "/",
            headers={
                "Origin": "http://203.0.113.20:8080",
                "X-Forwarded-Prefix": PREFIX,
                ASSERTION_HEADER: assertion,
            },
        )
    assert resp.status_code == 401
    assert "Enter access token" in resp.text


@pytest.mark.asyncio
async def test_no_headers_keeps_today_behaviour(tmp_path):
    app = _app(tmp_path, gateway_assertion_secret="")
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        locked = await client.get("/")
        assert locked.status_code == 401
        assert 'action="/unlock"' in locked.text
        assert 'href="/static/style.css"' in locked.text
        opened = await client.post(
            "/unlock", data={"token": TOKEN}, follow_redirects=False
        )
        assert opened.status_code == 303
        assert opened.headers["location"] == "/"
        sid = opened.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        home = await client.get("/", headers={"Cookie": f"cc_session={sid}"})
    assert home.status_code == 200
    assert 'href="/sessions/new"' in home.text


@pytest.mark.asyncio
async def test_health_and_static_stay_open(tmp_path):
    app = _app(tmp_path)
    transport = ASGITransport(app=app, client=("127.0.0.1", 443))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        health = await client.get("/health")
        css = await client.get("/static/style.css")
    assert health.status_code == 200
    assert health.json()["ok"] is True
    assert css.status_code == 200
    assert "Roboto Condensed" in css.text


def test_replay_refused_at_exact_exp_plus_skew():
    iat = 1_700_000_000
    ttl_s = 60
    exp = iat + ttl_s
    token = mint_owner_assertion(
        secret=SECRET,
        sub="owner@example.com",
        now=iat,
        ttl_s=ttl_s,
        nonce="boundary-nonce",
    )
    boundary = float(exp) + CLOCK_SKEW_S
    nonces = NonceCache()
    first = verify_owner_assertion(token, secret=SECRET, now=boundary, nonces=nonces)
    assert first is not None
    replay = verify_owner_assertion(token, secret=SECRET, now=boundary, nonces=nonces)
    assert replay is None


def test_iat_and_exp_must_be_json_integers():
    now = 1_700_000_030
    base = {
        "sub": "owner@example.com",
        "aud": "conference",
        "nonce": "int-only",
    }
    good = _signed({**base, "iat": 1_700_000_000, "exp": 1_700_000_060})
    assert verify_owner_assertion(good, secret=SECRET, now=now) is not None

    as_strings = _signed(
        {**base, "nonce": "str-iat", "iat": "1700000000", "exp": "1700000060"}
    )
    assert verify_owner_assertion(as_strings, secret=SECRET, now=now) is None

    as_floats = _signed(
        {**base, "nonce": "float-iat", "iat": 1_700_000_000.0, "exp": 1_700_000_060.5}
    )
    assert verify_owner_assertion(as_floats, secret=SECRET, now=now) is None


async def _asgi_get(app, assertion: str) -> tuple[int, str]:
    """GET / with a raw assertion header. Latin-1 is what the server receives."""
    chunks: list[bytes] = []
    status = {"code": 0}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:8080"),
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-host", b"gateway.example.com"),
            (b"x-forwarded-prefix", PREFIX.encode("ascii")),
            (b"origin", GW_ORIGIN.encode("ascii")),
            (b"x-yom-owner-assertion", assertion.encode("latin-1")),
        ],
        "client": ("127.0.0.1", 443),
        "server": ("127.0.0.1", 8080),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status["code"], b"".join(chunks).decode("utf-8", "replace")


@pytest.mark.asyncio
async def test_malformed_assertion_fails_closed_to_unlock(tmp_path):
    """Non-ASCII, oversized, and garbage assertions are 'no assertion', never 500."""
    app = _app(tmp_path)
    values = [
        "v1.\u00e9\u00e9.sig",
        "v1.aaaa.\u00e9",
        "v1." + ("A" * 40_000) + ".bbbb",
        "not a token !!!",
        "....",
        "v1..",
        "\u00e9" * 80,
    ]
    for raw in values:
        assert verify_owner_assertion(raw, secret=SECRET) is None
        code, text = await _asgi_get(app, raw)
        assert code == 401
        assert "Enter access token" in text
