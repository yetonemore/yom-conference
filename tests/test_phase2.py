"""Phase 2 test suite: web UI endpoints, phone-first flow, D18 controls."""

import asyncio
import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.models import Expert
from conference_engine.web.app import create_app


def make_web_config(tmp_path):
    """Config for web tests — mock providers, temp DB."""
    panel = [
        Expert(seat=1, alias="alpha-strategist", model="mock/test"),
        Expert(seat=2, alias="beta-contrarian", model="mock/test"),
        Expert(seat=3, alias="gamma-analyst", model="mock/test"),
    ]
    return EngineConfig(
        panel=panel,
        provider_mode="mock",
        max_rounds=5,
        max_experts=5,
        typical_experts=3,
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"),
        resource_log_dir=str(tmp_path / "resources"),
    )


@pytest.fixture
def app(tmp_path):
    return create_app(make_web_config(tmp_path), skip_auth=True)


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestHomePage:
    @pytest.mark.asyncio
    async def test_home_returns_200(self, client):
        resp = await client.get("/")
        assert resp.status_code == 200
        assert "Conference" in resp.text

    @pytest.mark.asyncio
    async def test_home_shows_new_button(self, client):
        resp = await client.get("/")
        assert "/sessions/new" in resp.text


class TestNewSessionForm:
    @pytest.mark.asyncio
    async def test_form_renders_panel(self, client):
        resp = await client.get("/sessions/new")
        assert resp.status_code == 200
        assert "alpha-strategist" in resp.text
        assert "beta-contrarian" in resp.text
        assert "gamma-analyst" in resp.text

    @pytest.mark.asyncio
    async def test_form_has_anonymity_toggle(self, client):
        resp = await client.get("/sessions/new")
        assert "anonymity" in resp.text.lower()


class TestCreateSession:
    @pytest.mark.asyncio
    async def test_create_redirects_to_session(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Design a REST API",
            "anonymity": "on",
            "chair_seat": "",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        assert resp.status_code == 303
        assert "/sessions/" in resp.headers["location"]

    @pytest.mark.asyncio
    async def test_create_with_no_seats_uses_default_panel(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Test default panel",
            "anonymity": "on",
        }, follow_redirects=False)
        assert resp.status_code == 303

    @pytest.mark.asyncio
    async def test_panel_cap_enforced(self, client, tmp_path):
        """C6: creating with too many experts shows error."""
        config = make_web_config(tmp_path)
        config.max_experts = 2
        config.panel = [
            Expert(seat=i, alias=f"e{i}", model="mock/test") for i in range(1, 7)
        ]
        app = create_app(config, skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/sessions", data={
                "prompt": "Too many experts",
                "anonymity": "on",
                "selected_seats": ["1", "2", "3", "4", "5", "6"],
            })
            assert resp.status_code == 400
            assert "max" in resp.text.lower()

    @pytest.mark.asyncio
    async def test_ghost_chair_rejected(self, client):
        """QDR review 2026-07-25: chair seat unchecked from the panel must be
        a 400 with an error, not a session whose chair nobody holds."""
        resp = await client.post("/sessions", data={
            "prompt": "Ghost chair",
            "anonymity": "on",
            "chair_seat": "3",
            "selected_seats": ["1", "2"],
        })
        assert resp.status_code == 400
        assert "seat" in resp.text.lower()


class TestSessionView:
    @pytest.mark.asyncio
    async def test_session_view_after_create(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "View test prompt",
            "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        session_url = resp.headers["location"]
        resp2 = await client.get(session_url)
        assert resp2.status_code == 200
        assert "View test prompt" in resp2.text
        assert "active" in resp2.text

    @pytest.mark.asyncio
    async def test_session_not_found(self, client):
        resp = await client.get("/sessions/nonexistent")
        assert resp.status_code == 404


class TestRoundFlow:
    async def _create_session(self, client, prompt="Round flow test"):
        resp = await client.post("/sessions", data={
            "prompt": prompt,
            "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        return resp.headers["location"]

    @pytest.mark.asyncio
    async def test_run_round_produces_takes(self, client):
        url = await self._create_session(client)
        resp = await client.post(f"{url}/round", follow_redirects=False)
        assert resp.status_code == 303
        # View session — should show takes
        resp2 = await client.get(url)
        assert "Round 1" in resp2.text
        assert "Curate" in resp2.text

    @pytest.mark.asyncio
    async def test_curate_keep_all(self, client):
        url = await self._create_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        # Curate: keep all (no exclude_seats)
        resp = await client.post(f"{url}/curate", data={
            "comment": "Good round",
        }, follow_redirects=False)
        assert resp.status_code == 303
        resp2 = await client.get(url)
        assert "Curated" in resp2.text
        assert "Good round" in resp2.text

    @pytest.mark.asyncio
    async def test_curate_exclude_seat(self, client):
        url = await self._create_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        resp = await client.post(f"{url}/curate", data={
            "comment": "",
            "exclude_seats": ["2"],
        }, follow_redirects=False)
        assert resp.status_code == 303
        resp2 = await client.get(url)
        assert "excluded" in resp2.text

    @pytest.mark.asyncio
    async def test_excuse_seat(self, client):
        url = await self._create_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        await client.post(f"{url}/curate", data={
            "comment": "",
            "excuse_seats": ["3"],
        }, follow_redirects=False)
        # Next round should have only 2 takes
        await client.post(f"{url}/round", follow_redirects=False)
        resp = await client.get(url)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_promote_chair(self, client):
        url = await self._create_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        await client.post(f"{url}/curate", data={
            "comment": "",
            "promote_chair_seat": "2",
        }, follow_redirects=False)
        resp = await client.get(url)
        assert "Chair: Seat 2" in resp.text

    @pytest.mark.asyncio
    async def test_multi_round_flow(self, client):
        url = await self._create_session(client)
        for i in range(3):
            await client.post(f"{url}/round", follow_redirects=False)
            await client.post(f"{url}/curate", data={"comment": f"Round {i+1} done"})
        resp = await client.get(url)
        assert "Round 3" in resp.text
        assert "History" in resp.text


class TestSessionLifecycle:
    async def _create_session(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Lifecycle test",
            "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        return resp.headers["location"]

    @pytest.mark.asyncio
    async def test_wrap_session(self, client):
        url = await self._create_session(client)
        resp = await client.post(f"{url}/wrap", follow_redirects=False)
        assert resp.status_code == 303
        resp2 = await client.get(url)
        assert "wrapped" in resp2.text

    @pytest.mark.asyncio
    async def test_summarize_session(self, client):
        url = await self._create_session(client)
        resp = await client.post(f"{url}/summarize", follow_redirects=False)
        assert resp.status_code == 303
        resp2 = await client.get(url)
        assert "summarizing" in resp2.text

    @pytest.mark.asyncio
    async def test_summarize_ui_does_not_promise_a_chair_summary(self, client):
        """BL-018/B: no chair model is called, so the UI must not say one is
        coming. This is the whole fix — if the old copy comes back, so does the
        lie. Guards both the pre-transition button and the post-transition card.
        """
        url = await self._create_session(client)
        before = await client.get(url)
        assert "Mark for summary" in before.text

        await client.post(f"{url}/summarize", follow_redirects=False)
        after = await client.get(url)
        assert "Awaiting chair summary" not in after.text
        assert "will produce" not in after.text
        assert "yours to write" in after.text

    @pytest.mark.asyncio
    async def test_toggle_anonymity(self, client):
        url = await self._create_session(client)
        # Initially ON
        resp = await client.get(url)
        assert "Anonymity ON" in resp.text
        # Toggle OFF
        await client.post(f"{url}/anonymity", follow_redirects=False)
        resp2 = await client.get(url)
        assert "Anonymity OFF" in resp2.text


class TestAnonymityInUI:
    """BL-022 / SPEC §4: the SUPERVISOR always sees attribution.

    This class previously asserted the opposite — that the supervisor view hid
    aliases while anonymity was ON. That was the M1 defect written down as a
    test: anonymity is a property of the expert-facing packet, and the supervisor
    cannot judge a take without knowing which model produced it. Packet-level
    anonymity is covered by tests/test_phase1.py::TestC2AnonymityContent and
    test_packet_window.py, which still assert aliases never reach experts.
    """

    @pytest.mark.asyncio
    async def test_supervisor_sees_alias_even_when_anonymity_on(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Anonymity UI test",
            "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        await client.post(f"{url}/round", follow_redirects=False)
        resp2 = await client.get(url)
        assert "alpha-strategist" in resp2.text, "SPEC §4: supervisor sees attribution"

    @pytest.mark.asyncio
    async def test_supervisor_sees_model_for_each_take(self, client):
        """Alias alone is not attribution — which model wrote it is the point."""
        resp = await client.post("/sessions", data={
            "prompt": "Model attribution test",
            "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        await client.post(f"{url}/round", follow_redirects=False)
        resp2 = await client.get(url)
        assert "mock/test" in resp2.text

    @pytest.mark.asyncio
    async def test_toggle_explains_it_applies_to_experts_only(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Toggle copy test",
            "anonymity": "on",
            "selected_seats": ["1", "2"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        resp2 = await client.get(url)
        assert "You always see who said what" in resp2.text

    @pytest.mark.asyncio
    async def test_attribution_survives_into_history(self, client):
        """Older rounds in the History panel must stay attributed too."""
        resp = await client.post("/sessions", data={
            "prompt": "History attribution",
            "anonymity": "on",
            "selected_seats": ["1", "2"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        await client.post(f"{url}/round", follow_redirects=False)
        await client.post(f"{url}/curate", data={"comment": "r1"})
        await client.post(f"{url}/round", follow_redirects=False)
        resp2 = await client.get(url)
        assert "alpha-strategist" in resp2.text

    @pytest.mark.asyncio
    async def test_non_anonymous_view_shows_alias(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Non-anon UI test",
            "anonymity": "off",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        await client.post(f"{url}/round", follow_redirects=False)
        resp2 = await client.get(url)
        assert "alpha-strategist" in resp2.text


class TestNoLostState:
    """Refresh must not lose state — session persisted in SQLite."""

    @pytest.mark.asyncio
    async def test_state_survives_refresh(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "Persistence test",
            "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        await client.post(f"{url}/round", follow_redirects=False)
        await client.post(f"{url}/curate", data={"comment": "Persisted comment"})
        # "Refresh" — just GET again
        resp2 = await client.get(url)
        assert "Persisted comment" in resp2.text
        assert "Curated" in resp2.text


class TestC7TokenAuth:
    """C7: token auth middleware blocks unauthenticated access."""

    @pytest.mark.asyncio
    async def test_unauthenticated_gets_401(self, tmp_path):
        config = make_web_config(tmp_path)
        config.auth_token = "test-secret-token"
        app = create_app(config, skip_auth=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/")
            assert resp.status_code == 401
            assert "access token" in resp.text.lower()

    @pytest.mark.asyncio
    async def test_valid_token_sets_cookie_and_redirects(self, tmp_path):
        config = make_web_config(tmp_path)
        config.auth_token = "test-secret-token"
        app = create_app(config, skip_auth=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                "/unlock", data={"token": "test-secret-token"}, follow_redirects=False
            )
            assert resp.status_code == 303
            assert "cc_session" in resp.headers.get("set-cookie", "")
            assert "test-secret-token" not in resp.headers.get("set-cookie", "")

    @pytest.mark.asyncio
    async def test_cookie_grants_access(self, tmp_path):
        config = make_web_config(tmp_path)
        config.auth_token = "test-secret-token"
        app = create_app(config, skip_auth=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                "/unlock", data={"token": "test-secret-token"}, follow_redirects=False
            )
            cookie = resp.headers.get("set-cookie", "")
            assert "test-secret-token" not in cookie
            resp2 = await c.get("/")
            assert resp2.status_code == 200
            assert "Conference" in resp2.text
            c.cookies.set("cc_session", "test-secret-token")
            resp3 = await c.get("/")
            assert resp3.status_code == 401

    @pytest.mark.asyncio
    async def test_wrong_token_rejected(self, tmp_path):
        config = make_web_config(tmp_path)
        config.auth_token = "correct-token"
        app = create_app(config, skip_auth=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/?token=wrong-token", follow_redirects=False)
            # Wrong token shows the form (401), not a redirect
            assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_static_assets_bypass_auth(self, tmp_path):
        config = make_web_config(tmp_path)
        config.auth_token = "test-secret-token"
        app = create_app(config, skip_auth=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/static/style.css")
            assert resp.status_code == 200


class TestPhase2PolishOfflineAssets:
    """BL-014 / BL-011: no external CDN assets; self-hosted htmx + fonts."""

    def test_base_html_no_cdn(self):
        from pathlib import Path
        base = Path(__file__).resolve().parents[1] / "src/conference_engine/web/templates/base.html"
        text = base.read_text(encoding="utf-8")
        assert "unpkg" not in text
        assert "cdn." not in text.lower()
        assert "https://" not in text
        assert "htmx.min.js" in text
        assert "/static/htmx.min.js" in text

    @pytest.mark.asyncio
    async def test_htmx_and_fonts_served(self, client):
        htmx = await client.get("/static/htmx.min.js")
        assert htmx.status_code == 200
        assert len(htmx.content) > 1000
        css = await client.get("/static/style.css")
        assert css.status_code == 200
        assert "Roboto Condensed" in css.text
        assert "fonts/RobotoCondensed-Regular.woff2" in css.text
        font = await client.get("/static/fonts/RobotoCondensed-Regular.woff2")
        assert font.status_code == 200
        assert font.content[:4] == b"wOF2"


class TestServeHandoffAndTokenGuard:
    """BL-012 auth URL handoff + BL-013 change-me guard."""

    def test_auth_urls_never_print_unspecified_bind(self):
        from conference_engine.cli import pick_auth_display_urls
        urls = pick_auth_display_urls("0.0.0.0", 8080, "secret")
        assert urls
        for _label, url in urls:
            assert "0.0.0.0" not in url
            assert ":///" not in url
            assert url.startswith("http://")
            assert "code=secret" in url
            assert "token=" not in url

    def test_auth_urls_loopback_literal(self):
        from conference_engine.cli import pick_auth_display_urls
        urls = pick_auth_display_urls("127.0.0.1", 8080, "t")
        assert len(urls) == 1
        assert urls[0][1] == "http://127.0.0.1:8080/?code=t"

    def test_refuse_default_token_on_lan_bind(self, monkeypatch):
        from conference_engine.cli import _cmd_serve
        from conference_engine.config import EngineConfig
        from types import SimpleNamespace

        config = EngineConfig(auth_token="change-me", host="0.0.0.0", port=8080)
        args = SimpleNamespace(host="0.0.0.0", port=8080, reload=False)

        def _fail_run(*_a, **_k):
            raise AssertionError("uvicorn must not start when token is change-me on LAN")

        monkeypatch.setattr("uvicorn.run", _fail_run)
        with pytest.raises(SystemExit) as ei:
            _cmd_serve(args, config)
        assert ei.value.code == 2

    def test_localhost_default_token_warns_but_starts(self, monkeypatch, tmp_path):
        from conference_engine.cli import _cmd_serve
        from conference_engine.config import EngineConfig
        from types import SimpleNamespace

        started = {"ok": False}

        def fake_run(app, host, port, reload=False, **kwargs):
            started["ok"] = True
            assert kwargs.get("proxy_headers") is False

        monkeypatch.setattr("uvicorn.run", fake_run)
        config = EngineConfig(
            auth_token="change-me", host="127.0.0.1", port=8080,
            sessions_dir=str(tmp_path / "sessions"),
            artifacts_dir=str(tmp_path / "minutes"),
            resource_log_dir=str(tmp_path / "resources"),
            templates_dir=str(tmp_path / "templates"),
        )
        args = SimpleNamespace(host="127.0.0.1", port=8080, reload=False)
        _cmd_serve(args, config)
        assert started["ok"] is True

    def test_real_token_allows_lan_bind(self, monkeypatch, tmp_path):
        from conference_engine.cli import _cmd_serve
        from conference_engine.config import EngineConfig
        from types import SimpleNamespace

        started = {"ok": False}

        def fake_run(app, host, port, reload=False, **kwargs):
            started["ok"] = True
            assert kwargs.get("proxy_headers") is False

        monkeypatch.setattr("uvicorn.run", fake_run)
        config = EngineConfig(
            auth_token="real-secret-token-0123456789", host="0.0.0.0", port=8080,
            sessions_dir=str(tmp_path / "sessions"),
            artifacts_dir=str(tmp_path / "minutes"),
            resource_log_dir=str(tmp_path / "resources"),
            templates_dir=str(tmp_path / "templates"),
        )
        args = SimpleNamespace(host="0.0.0.0", port=8080, reload=False)
        _cmd_serve(args, config)
        assert started["ok"] is True


class TestBL020CookieHardening:
    """BL-020 plus the POST unlock. The cookie is a server-side session id."""

    @pytest.mark.asyncio
    async def test_wrong_token_still_rejected(self, tmp_path):
        """Constant-time compare must not change the actual answer."""
        cfg = make_web_config(tmp_path)
        cfg.auth_token = "real-secret"
        app = create_app(cfg)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/?token=wrong-secret", follow_redirects=False)
            assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_right_token_still_accepted(self, tmp_path):
        cfg = make_web_config(tmp_path)
        cfg.auth_token = "real-secret"
        app = create_app(cfg)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                "/unlock", data={"token": "real-secret"}, follow_redirects=False
            )
            assert resp.status_code == 303
            assert "cc_session" in resp.headers.get("set-cookie", "")
            assert "real-secret" not in resp.headers.get("set-cookie", "")

    @pytest.mark.asyncio
    async def test_no_secure_flag_on_plain_http(self, tmp_path):
        """Plain HTTP must not set Secure. A phone on that origin would drop
        the cookie, and every request would bounce to the token form."""
        cfg = make_web_config(tmp_path)
        cfg.auth_token = "plain-http-token"
        app = create_app(cfg)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                "/unlock", data={"token": "plain-http-token"}, follow_redirects=False
            )
            assert "Secure" not in resp.headers.get("set-cookie", "")

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_secure_flag_when_app_terminates_tls(self, tmp_path):
        """Direct TLS presents an https request, so the cookie is Secure."""
        cfg = make_web_config(tmp_path)
        cfg.auth_token = "tls-token"
        cfg.tls_certfile = "/etc/ssl/cert.pem"
        cfg.tls_keyfile = "/etc/ssl/key.pem"
        app = create_app(cfg)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://test") as c:
            resp = await c.post(
                "/unlock", data={"token": "tls-token"}, follow_redirects=False
            )
            assert "Secure" in resp.headers.get("set-cookie", "")

    @pytest.mark.asyncio
    async def test_secure_flag_behind_https_reverse_proxy(self, tmp_path):
        """Caddy does TLS. Only the loopback proxy may say so via X-Forwarded-Proto."""
        cfg = make_web_config(tmp_path)
        cfg.auth_token = "proxy-token"
        cfg.public_url = "https://conference.example.com"
        cfg.trusted_proxies = ["127.0.0.1"]
        app = create_app(cfg)
        transport = ASGITransport(app=app, client=("127.0.0.1", 123))
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                "/unlock",
                data={"token": "proxy-token"},
                headers={"X-Forwarded-Proto": "https"},
                follow_redirects=False,
            )
            assert "Secure" in resp.headers.get("set-cookie", "")

    @pytest.mark.asyncio
    async def test_cookie_stays_httponly_and_lax(self, tmp_path):
        cfg = make_web_config(tmp_path)
        cfg.auth_token = "flags-token"
        app = create_app(cfg)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                "/unlock", data={"token": "flags-token"}, follow_redirects=False
            )
            cookie = resp.headers.get("set-cookie", "")
            assert "HttpOnly" in cookie
            assert "samesite=lax" in cookie.lower()
