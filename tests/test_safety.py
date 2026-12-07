"""Safety guards that must survive the later participant-interface rewrite.

Each test names one behaviour the engine has to keep: finished sessions stay
final, and a refused transition is an error rather than a rewritten record.
"""

import asyncio
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import conference_engine.expert_caller as ec
from conference_engine.cli import EXAMPLE_CONFIG_LINE, _cmd_demo, _cmd_serve
from conference_engine.config import EngineConfig, load_config
from conference_engine.curation import default_curation
from conference_engine.expert_caller import call_experts
from conference_engine.models import Expert, SessionStatus, TakeStatus
from conference_engine.packet_builder import build_packet
from conference_engine.round_manager import RoundManager, SessionNotActive
from conference_engine.session_store import SessionLocks, SessionStore
from conference_engine.stenographer import Stenographer
from conference_engine.web.app import create_app


def make_manager(tmp_path: Path | None = None):
    panel = [Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test") for i in range(3)]
    cfg = EngineConfig(panel=panel, provider_mode="mock", max_rounds=10)
    steno = None
    if tmp_path is not None:
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
    return RoundManager(cfg, stenographer=steno)


def _snapshot(directory: Path) -> dict[str, bytes]:
    if not directory.exists():
        return {}
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}


class TestFinishedSessionsAreFinal:
    """S1 — each forbidden status transition is refused and leaves the record."""

    def test_wrapped_session_cannot_return_to_summarising(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Final")
        mgr.wrap_session(session)
        with pytest.raises(SessionNotActive, match="finished session"):
            mgr.request_summary(session)
        assert session.status == SessionStatus.WRAPPED

    def test_wrapped_session_cannot_be_wrapped_again(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Final")
        mgr.wrap_session(session)
        with pytest.raises(SessionNotActive, match="cannot be wrapped again"):
            mgr.wrap_session(session)
        assert session.status == SessionStatus.WRAPPED

    def test_summarizing_session_cannot_be_summarised_again(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Final")
        mgr.request_summary(session)
        with pytest.raises(SessionNotActive, match="minutes were not overwritten"):
            mgr.request_summary(session)
        assert session.status == SessionStatus.SUMMARIZING

    def test_setup_session_cannot_be_wrapped(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Final")
        session.status = SessionStatus.SETUP
        with pytest.raises(SessionNotActive):
            mgr.wrap_session(session)
        assert session.status == SessionStatus.SETUP

    def test_setup_session_cannot_be_summarised(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Final")
        session.status = SessionStatus.SETUP
        with pytest.raises(SessionNotActive):
            mgr.request_summary(session)
        assert session.status == SessionStatus.SETUP

    def test_refused_summary_does_not_overwrite_minutes(self, tmp_path):
        mgr = make_manager(tmp_path)
        session = mgr.create_session(prompt="Final")
        mgr.wrap_session(session)
        minutes = tmp_path / "minutes"
        before = _snapshot(minutes)
        assert before, "wrap must have written the minutes"
        assert any(b"wrapped" in body for body in before.values())
        with pytest.raises(SessionNotActive):
            mgr.request_summary(session)
        assert _snapshot(minutes) == before

    def test_refused_wrap_does_not_overwrite_minutes(self, tmp_path):
        mgr = make_manager(tmp_path)
        session = mgr.create_session(prompt="Final")
        mgr.wrap_session(session)
        minutes = tmp_path / "minutes"
        before = _snapshot(minutes)
        with pytest.raises(SessionNotActive):
            mgr.wrap_session(session)
        assert _snapshot(minutes) == before
        assert session.status == SessionStatus.WRAPPED

    def test_summarizing_session_can_still_be_wrapped(self):
        """ACTIVE → SUMMARIZING → WRAPPED stays legal. Only the way back is closed."""
        mgr = make_manager()
        session = mgr.create_session(prompt="Final")
        mgr.request_summary(session)
        mgr.wrap_session(session)
        assert session.status == SessionStatus.WRAPPED


class TestMissingConfigIsLoud:
    """S7 — a missing config.yaml that falls back to the example is visible."""

    def test_missing_config_logs_warning_and_sets_flag(self, tmp_path, monkeypatch, caplog):
        example = tmp_path / "config.example.yaml"
        example.write_text("session:\n  max_rounds: 4\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        with caplog.at_level("WARNING", logger="conference_engine.config"):
            cfg = load_config()
        assert cfg.loaded_example_config is True
        assert cfg.max_rounds == 4
        assert any("config.example.yaml" in rec.message for rec in caplog.records)
        assert any(rec.levelname == "WARNING" for rec in caplog.records)

    def test_present_config_yaml_is_quiet(self, tmp_path, monkeypatch, caplog):
        (tmp_path / "config.example.yaml").write_text(
            "session:\n  max_rounds: 4\n", encoding="utf-8"
        )
        (tmp_path / "config.yaml").write_text(
            "session:\n  max_rounds: 7\n", encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)
        with caplog.at_level("WARNING", logger="conference_engine.config"):
            cfg = load_config()
        assert cfg.loaded_example_config is False
        assert cfg.max_rounds == 7
        assert not any("loaded example config" in rec.message for rec in caplog.records)

    def test_health_json_reports_example_config(self, tmp_path):
        cfg = _web_config(tmp_path)
        cfg.loaded_example_config = True
        app = create_app(cfg, skip_auth=False)
        transport = ASGITransport(app=app)

        async def probe():
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                open_probe = await client.get("/health")
                hidden = await client.get("/")
                return open_probe, hidden

        health, home = asyncio.run(probe())
        assert health.status_code == 200
        assert health.json() == {"ok": True, "example_config": True}
        assert home.status_code == 401

    def test_health_json_false_when_config_was_loaded(self, tmp_path):
        cfg = _web_config(tmp_path)
        app = create_app(cfg, skip_auth=True)
        transport = ASGITransport(app=app)

        async def probe():
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get("/health")

        health = asyncio.run(probe())
        assert health.json()["example_config"] is False

    def test_demo_prints_example_config_line(self, tmp_path, capsys):
        cfg = EngineConfig(panel=_panel(1), provider_mode="mock", max_rounds=1)
        cfg.loaded_example_config = True
        cfg.artifacts_dir = str(tmp_path / "minutes")
        cfg.resource_log_dir = str(tmp_path / "resources")
        store = SessionStore(str(tmp_path / "sessions" / "demo.db"))
        try:
            asyncio.run(_cmd_demo(type("A", (), {"rounds": 1, "prompt": "loud"})(), cfg, store))
        finally:
            store.close()
        err = capsys.readouterr().err
        assert err.strip().splitlines()[0] == EXAMPLE_CONFIG_LINE

    def test_serve_prints_example_config_line(self, monkeypatch, capsys, tmp_path):
        cfg = EngineConfig(provider_mode="mock")
        cfg.loaded_example_config = True
        cfg.auth_token = "change-me"
        cfg.host = "127.0.0.1"
        cfg.sessions_dir = str(tmp_path / "sessions")
        cfg.artifacts_dir = str(tmp_path / "minutes")
        cfg.resource_log_dir = str(tmp_path / "resources")
        cfg.templates_dir = str(tmp_path / "templates")

        def _no_serve(*args, **kwargs):
            return None

        import uvicorn
        monkeypatch.setattr(uvicorn, "run", _no_serve)
        _cmd_serve(type("A", (), {"host": None, "port": None, "reload": False})(), cfg)
        err = capsys.readouterr().err
        assert EXAMPLE_CONFIG_LINE in err


def _panel(n=2):
    return [Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test") for i in range(n)]


class TestEmptyReplyIsFailed:
    """A blank provider reply is a FAILED take and never enters the next packet.

    Anonymity ON is a second empty guard. These cases also run with it OFF,
    so the check in ``_take_from_text`` fails the test on its own.
    """

    @pytest.mark.parametrize("anonymity", [True, False])
    def test_empty_reply_is_a_failed_take(self, monkeypatch, anonymity):
        async def blank(expert, packet, timeout_s=None):
            return ""

        monkeypatch.setattr(ec, "_litellm_response", blank)
        takes = asyncio.run(
            call_experts(
                _panel(1), "packet", 1, provider_mode="live", anonymity=anonymity
            )
        )
        assert takes[0].status == TakeStatus.FAILED
        assert takes[0].content == "[ERROR] Expert 1: empty reply"
        assert takes[0].status != TakeStatus.KEPT

    @pytest.mark.parametrize("anonymity", [True, False])
    def test_whitespace_reply_is_a_failed_take(self, monkeypatch, anonymity):
        async def blank(expert, packet, timeout_s=None):
            return " \n\t "

        monkeypatch.setattr(ec, "_litellm_response", blank)
        takes = asyncio.run(
            call_experts(
                _panel(1), "packet", 1, provider_mode="live", anonymity=anonymity
            )
        )
        assert takes[0].status == TakeStatus.FAILED
        assert "empty reply" in takes[0].content
        assert " \n\t " not in takes[0].content

    @pytest.mark.parametrize("anonymity", [True, False])
    def test_empty_reply_never_enters_the_next_packet(self, monkeypatch, anonymity):
        async def blank_seat_2(expert, packet, timeout_s=None):
            if expert.seat == 2:
                return "   "
            return "a real contribution from seat 1"

        monkeypatch.setattr(ec, "_litellm_response", blank_seat_2)
        cfg = EngineConfig(panel=_panel(2), provider_mode="live", max_rounds=5)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Blank must not travel", anonymity=anonymity)
        asyncio.run(mgr.run_round(session))
        by_seat = {t.seat: t for t in session.rounds[0].takes}
        assert by_seat[2].status == TakeStatus.FAILED
        mgr.curate(session, default_curation(1))
        packet = build_packet(session, 2)
        assert "a real contribution from seat 1" in packet
        assert "empty reply" not in packet
        assert by_seat[2].content not in packet


def _web_config(tmp_path):
    panel = [Expert(seat=1, alias="alpha", model="mock/test")]
    return EngineConfig(
        panel=panel,
        provider_mode="mock",
        max_rounds=5,
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"),
        resource_log_dir=str(tmp_path / "resources"),
    )


class TestCancellation:
    """S5 — a cancelled seat is a FAILED take; a cancelled round is re-raised."""

    def test_cancelled_seat_is_a_failed_take_labelled_cancelled(self, monkeypatch):
        original = ec._call_single

        async def cancel_seat_2(expert, packet, round_number, provider_mode, timeout_s=None):
            if expert.seat == 2:
                raise asyncio.CancelledError()
            return await original(expert, packet, round_number, provider_mode, timeout_s)

        monkeypatch.setattr(ec, "_call_single", cancel_seat_2)
        takes = asyncio.run(
            call_experts(_panel(3), "packet", 1, provider_mode="mock", timeout_s=2)
        )
        by_seat = {t.seat: t for t in takes}
        assert by_seat[1].status == TakeStatus.KEPT
        assert by_seat[3].status == TakeStatus.KEPT
        assert by_seat[2].status == TakeStatus.FAILED
        assert by_seat[2].content == "[ERROR] Expert 2: cancelled"
        assert "expert-2" not in by_seat[2].content

    def test_cancelled_round_reraises_cancelled_error(self, monkeypatch):
        async def slow(expert, packet, round_number, provider_mode, timeout_s=None):
            await asyncio.sleep(30)
            raise AssertionError("cancelled round must not finish the seat call")

        monkeypatch.setattr(ec, "_call_single", slow)

        async def run():
            task = asyncio.create_task(
                call_experts(_panel(2), "packet", 1, provider_mode="mock", timeout_s=None)
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(run())


class _LiteLLMChoice:
    def __init__(self, content):
        self.message = type("M", (), {"content": content})()


class _LiteLLMResponse:
    def __init__(self, content):
        self.choices = [_LiteLLMChoice(content)]


class TestLiteLLMResponse:
    """S3 — the real call shape, with litellm.acompletion mocked. No provider."""

    def _expert(self):
        return Expert(seat=1, alias="hidden-alias", model="openai/gpt-4o-mini")

    @pytest.mark.asyncio
    async def test_litellm_normal_reply(self, monkeypatch):
        import litellm

        seen = {}

        async def fake(**kwargs):
            seen.update(kwargs)
            return _LiteLLMResponse("hello from the model")

        monkeypatch.setattr(litellm, "acompletion", fake)
        text = await ec._litellm_response(self._expert(), "the packet", timeout_s=15)
        assert text == "hello from the model"
        assert seen["model"] == "openai/gpt-4o-mini"
        assert seen["messages"] == [{"role": "user", "content": "the packet"}]
        assert seen["timeout"] == 15
        assert seen["temperature"] == 0.7
        assert seen["max_tokens"] == 2000
        assert "hidden-alias" not in text

    @pytest.mark.parametrize("content", [None, ""])
    @pytest.mark.asyncio
    async def test_litellm_empty_reply(self, monkeypatch, content):
        import litellm

        async def fake(**kwargs):
            return _LiteLLMResponse(content)

        monkeypatch.setattr(litellm, "acompletion", fake)
        text = await ec._litellm_response(self._expert(), "packet", timeout_s=None)
        assert text == ""

    @pytest.mark.asyncio
    async def test_litellm_timeout(self, monkeypatch):
        import litellm

        async def fake(**kwargs):
            assert kwargs["timeout"] == 3
            raise TimeoutError("deadline")

        monkeypatch.setattr(litellm, "acompletion", fake)
        with pytest.raises(TimeoutError, match="deadline"):
            await ec._litellm_response(self._expert(), "packet", timeout_s=3)

    @pytest.mark.asyncio
    async def test_litellm_provider_exception(self, monkeypatch):
        import litellm

        async def fake(**kwargs):
            raise RuntimeError("provider 500")

        monkeypatch.setattr(litellm, "acompletion", fake)
        with pytest.raises(RuntimeError, match="provider 500"):
            await ec._litellm_response(self._expert(), "packet", timeout_s=4)

    def test_litellm_pin_is_a_tested_range(self):
        root = Path(__file__).resolve().parent.parent
        req = (root / "requirements.txt").read_text(encoding="utf-8")
        project = (root / "pyproject.toml").read_text(encoding="utf-8")
        pin = "litellm>=1.109.1,<1.110.0"
        assert pin in req
        assert pin in project


class TestAiosqliteDropped:
    """S9 — the store uses stdlib sqlite3. aiosqlite is not imported."""

    def test_aiosqlite_is_not_a_dependency_and_is_not_imported(self):
        root = Path(__file__).resolve().parent.parent
        req = (root / "requirements.txt").read_text(encoding="utf-8")
        project = (root / "pyproject.toml").read_text(encoding="utf-8")
        assert "aiosqlite" not in req
        assert "aiosqlite" not in project
        src = root / "src"
        for path in src.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "aiosqlite" not in text, path.name
        import conference_engine.session_store as store
        assert store.sqlite3.__name__ == "sqlite3"


class TestLocksEvictedAndNudgeOffPath:
    """S6 — locks leave with the session; the Telegram nudge does not block."""

    def test_wrap_evicts_session_lock(self):
        locks = SessionLocks()
        mgr = RoundManager(EngineConfig(panel=_panel(1), provider_mode="mock"), locks=locks)
        session = mgr.create_session(prompt="lock")
        locks.get(session.id)
        assert len(locks) == 1
        mgr.wrap_session(session)
        assert session.id not in locks._locks
        assert len(locks) == 0

    def test_delete_evicts_session_lock(self, tmp_path):
        locks = SessionLocks()
        store = SessionStore(str(tmp_path / "s.db"), locks=locks)
        mgr = RoundManager(EngineConfig(panel=_panel(1), provider_mode="mock"), store=store)
        session = mgr.create_session(prompt="lock")
        locks.get(session.id)
        store.delete(session.id)
        assert store.load(session.id) is None
        assert session.id not in locks._locks
        store.close()

    @pytest.mark.asyncio
    async def test_evict_waits_until_the_holder_releases(self):
        locks = SessionLocks()
        async with locks.hold("sid"):
            locks.evict("sid")
            assert "sid" in locks._locks
        assert "sid" not in locks._locks

    @pytest.mark.asyncio
    async def test_web_wrap_evicts_the_lock(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "lock",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            session_id = url.rstrip("/").split("/")[-1]
            # Touch the lock the way a request does, then wrap.
            app.state.locks.get(session_id)
            assert session_id in app.state.locks._locks
            wrapped = await client.post(f"{url}/wrap", follow_redirects=False)
        assert wrapped.status_code == 303
        assert session_id not in app.state.locks._locks

    @pytest.mark.asyncio
    async def test_round_does_not_wait_for_telegram_nudge(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        app.state.nudge.bot_token = "test-token"
        app.state.nudge.chat_id = "1"
        app.state.nudge.timeout = 5.0
        release = asyncio.Event()
        started = asyncio.Event()

        async def slow_nudge(session_id, round_number):
            started.set()
            await release.wait()
            return True

        app.state.nudge.notify_round_complete = slow_nudge
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "nudge",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            loop = asyncio.get_running_loop()
            start = loop.time()
            resp = await asyncio.wait_for(
                client.post(f"{url}/round", follow_redirects=False),
                timeout=1.0,
            )
            elapsed = loop.time() - start
        assert resp.status_code == 303
        assert elapsed < 0.8
        await asyncio.wait_for(started.wait(), timeout=1.0)
        release.set()
        if app.state.background_tasks:
            await asyncio.wait(app.state.background_tasks, timeout=1.0)

    @pytest.mark.asyncio
    async def test_nudge_timeout_does_not_hold_the_round(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        app.state.nudge.bot_token = "test-token"
        app.state.nudge.chat_id = "1"
        app.state.nudge.timeout = 0.05

        async def hang(session_id, round_number):
            await asyncio.sleep(30)
            return True

        app.state.nudge.notify_round_complete = hang
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "nudge",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            resp = await asyncio.wait_for(
                client.post(f"{url}/round", follow_redirects=False),
                timeout=1.0,
            )
        assert resp.status_code == 303
        pending = list(app.state.background_tasks)
        if pending:
            done, still = await asyncio.wait(pending, timeout=1.0)
            assert not still


class TestBadFormInputIs400:
    """S2 — non-numeric chair, exclude, and excuse values are a 400, not a 500."""

    async def _client(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        return app, transport

    @pytest.mark.asyncio
    async def test_non_numeric_chair_seat_is_400(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/sessions", data={
                "prompt": "Bad chair",
                "anonymity": "on",
                "chair_seat": "abc",
                "selected_seats": ["1"],
            })
            home = await client.get("/")
        assert resp.status_code == 400
        assert "chair_seat" in resp.text
        assert "abc" in resp.text
        assert "Bad chair" not in home.text

    @pytest.mark.asyncio
    async def test_non_numeric_exclude_list_is_400(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "Curate",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            await client.post(f"{url}/round", follow_redirects=True)
            resp = await client.post(f"{url}/curate", data={
                "comment": "",
                "exclude_seats": ["zzz"],
            })
            page = await client.get(url)
        assert resp.status_code == 400
        assert "exclude_seats" in resp.text
        assert "zzz" in resp.text
        assert "needs curation" in page.text.lower() or "Curate" in page.text or page.status_code == 200

    @pytest.mark.asyncio
    async def test_non_numeric_excuse_list_is_400(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "Curate",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            await client.post(f"{url}/round", follow_redirects=True)
            resp = await client.post(f"{url}/curate", data={"excuse_seats": ["nope"]})
        assert resp.status_code == 400
        assert "excuse_seats" in resp.text
        assert "nope" in resp.text

    @pytest.mark.asyncio
    async def test_non_numeric_promote_chair_is_400(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "Curate",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            await client.post(f"{url}/round", follow_redirects=True)
            resp = await client.post(f"{url}/curate", data={"promote_chair_seat": "abc"})
        assert resp.status_code == 400
        assert "promote_chair_seat" in resp.text


class TestFinishedSessionRoutes:
    """The web layer must answer 409, not crash, when the engine refuses."""

    @pytest.mark.asyncio
    async def test_web_wrap_then_summarize_is_409(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "Final",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            wrapped = await client.post(f"{url}/wrap", follow_redirects=False)
            assert wrapped.status_code == 303
            refused = await client.post(f"{url}/summarize", follow_redirects=False)
        assert refused.status_code == 409
        assert "finished session" in refused.text
        assert "summarizing" not in refused.text.lower() or "cannot go back" in refused.text

    @pytest.mark.asyncio
    async def test_web_double_wrap_is_409(self, tmp_path):
        app = create_app(_web_config(tmp_path), skip_auth=True)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/sessions", data={
                "prompt": "Final",
                "anonymity": "on",
                "chair_seat": "",
                "selected_seats": ["1"],
            }, follow_redirects=False)
            url = created.headers["location"]
            first = await client.post(f"{url}/wrap", follow_redirects=False)
            assert first.status_code == 303
            second = await client.post(f"{url}/wrap", follow_redirects=False)
        assert second.status_code == 409
        assert "cannot be wrapped again" in second.text
