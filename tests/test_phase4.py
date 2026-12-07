"""Phase 4 test suite — hardening / deploy pack.

Covers the buildable pieces (all with mock providers, no network, no VM):
resource telemetry logging, the RoundManager timing hook, and the one-way
Telegram nudge (disabled-by-default, message shape, enabled gate). The live-VM /
real-provider gate run is human/infra and is not asserted here.
"""

import asyncio
import json

import pytest

from conference_engine.config import EngineConfig, load_config
from conference_engine.curation import default_curation
from conference_engine.models import CurationAction, Expert
from conference_engine.notify import TelegramNudge
from conference_engine.resource_log import ResourceLogger, sample_rss_mb
from conference_engine.round_manager import RoundManager
from conference_engine.session_store import SessionStore


def make_experts(n=3):
    return [Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test") for i in range(n)]


class TestResourceLogger:
    def test_record_writes_jsonl_line(self, tmp_path):
        logger = ResourceLogger(str(tmp_path), machine="local")
        rec = logger.record(session_id="abc123", round_number=2, experts=3,
                             wall_s=1.2345, cpu_s=0.0678)
        files = list(tmp_path.glob("resources-local-*.log"))
        assert len(files) == 1
        lines = files[0].read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed["session"] == "abc123"
        assert parsed["round"] == 2
        assert parsed["experts"] == 3
        assert parsed["wall_s"] == 1.234  # rounded to 3 dp
        assert parsed["cpu_s"] == 0.068
        assert "rss_mb" in parsed  # float on Linux, None on Windows
        assert rec["session"] == "abc123"

    def test_appends_multiple_rounds(self, tmp_path):
        logger = ResourceLogger(str(tmp_path), machine="local")
        logger.record(session_id="s", round_number=1, experts=3, wall_s=1, cpu_s=0.1)
        logger.record(session_id="s", round_number=2, experts=3, wall_s=1, cpu_s=0.1)
        files = list(tmp_path.glob("resources-local-*.log"))
        assert len(files) == 1
        assert len(files[0].read_text(encoding="utf-8").strip().splitlines()) == 2

    def test_sample_rss_mb_type(self):
        val = sample_rss_mb()
        assert val is None or isinstance(val, float)

    def test_record_never_raises_on_bad_dir(self, tmp_path):
        # Point at a path that cannot be created (a file, not a dir).
        clash = tmp_path / "afile"
        clash.write_text("x", encoding="utf-8")
        logger = ResourceLogger(str(clash / "sub"), machine="local")
        # Must swallow the OSError and still return the record.
        rec = logger.record(session_id="s", round_number=1, experts=1, wall_s=1, cpu_s=0.1)
        assert rec["round"] == 1


class TestRoundManagerResourceHook:
    def test_run_round_writes_telemetry(self, tmp_path):
        cfg = EngineConfig(panel=make_experts(3), provider_mode="mock", max_rounds=5)
        store = SessionStore(str(tmp_path / "sessions" / "test.db"))
        logger = ResourceLogger(str(tmp_path / "res"), machine="local")
        manager = RoundManager(cfg, store, resource_logger=logger)
        session = manager.create_session(prompt="telemetry test")

        r1 = asyncio.run(manager.run_round(session))
        # BL-016: the engine now requires the previous round to be curated
        # before the next one starts.
        manager.curate(session, default_curation(r1.number))
        asyncio.run(manager.run_round(session))

        files = list((tmp_path / "res").glob("resources-local-*.log"))
        assert len(files) == 1
        lines = files[0].read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        first = json.loads(lines[0])
        assert first["round"] == 1 and first["experts"] == 3
        assert first["wall_s"] >= 0 and first["cpu_s"] >= 0
        store.close()

    def test_run_round_noop_without_logger(self, tmp_path):
        cfg = EngineConfig(panel=make_experts(2), provider_mode="mock")
        store = SessionStore(str(tmp_path / "sessions" / "test.db"))
        manager = RoundManager(cfg, store)  # no resource logger
        session = manager.create_session(prompt="no telemetry")
        asyncio.run(manager.run_round(session))  # must not raise
        store.close()


class TestTelegramNudge:
    def test_disabled_by_default(self, monkeypatch):
        monkeypatch.delenv("CONFERENCE_TG_BOT_TOKEN", raising=False)
        monkeypatch.delenv("CONFERENCE_TG_CHAT_ID", raising=False)
        nudge = TelegramNudge.from_env()
        assert nudge.enabled is False
        # notify is a no-op that returns False without any network call
        assert asyncio.run(nudge.notify_round_complete("abc", 1)) is False

    def test_enabled_when_both_creds_present(self):
        nudge = TelegramNudge(bot_token="tok", chat_id="42")
        assert nudge.enabled is True

    def test_message_includes_link_when_public_url_set(self):
        nudge = TelegramNudge(bot_token="t", chat_id="1",
                              public_url="https://conf.example.com/")
        msg = nudge.build_message("abc123", 3)
        assert "round 3 complete" in msg
        assert "https://conf.example.com/sessions/abc123" in msg

    def test_message_no_link_without_public_url(self):
        nudge = TelegramNudge(bot_token="t", chat_id="1")
        msg = nudge.build_message("abc123", 2)
        assert "round 2 complete" in msg
        assert "http" not in msg

    def test_notify_best_effort_swallows_post_failure(self, monkeypatch):
        nudge = TelegramNudge(bot_token="t", chat_id="1")

        def boom(text):
            raise RuntimeError("network down")

        monkeypatch.setattr(nudge, "_post_sync", boom)
        # to_thread will surface the exception; notify must swallow it -> False
        assert asyncio.run(nudge.notify_round_complete("abc", 1)) is False


class TestConfigPhase4:
    def test_defaults_present(self):
        cfg = load_config()
        assert cfg.resource_log_dir == "logs/resources"
        # public_url / tls default to empty (opt-in via env)
        assert cfg.public_url == ""
        assert cfg.tls_certfile == "" and cfg.tls_keyfile == ""
