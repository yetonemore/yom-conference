"""BL-019 / H4 + BL-023 / M4 — a bad provider must not stall or pollute a round.

H4: `_litellm_response` called `acompletion` with no timeout and `call_experts`
gathered the lot, so one hung provider stalled the whole round indefinitely.

M4: `apply_curation` set every take not explicitly excluded to KEPT, so
"[ERROR] Expert 2: provider error — RuntimeError" was a KEPT take and got
broadcast to the panel as if it were an expert opinion.

The two pair up: the timeout produces the error take, the status policy keeps
it out of the next packet.
"""

import asyncio

import pytest

import conference_engine.expert_caller as ec
from conference_engine.config import EngineConfig
from conference_engine.curation import apply_curation, default_curation
from conference_engine.expert_caller import call_experts
from conference_engine.models import (
    CurationAction,
    Expert,
    Round,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.packet_builder import build_packet
from conference_engine.round_manager import RoundManager


def make_experts(n=3):
    return [Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test") for i in range(n)]


class TestExpertTimeout:
    def test_hung_expert_times_out_instead_of_stalling(self, monkeypatch):
        """A provider that never returns must not hold the round open."""
        async def hang(expert, packet, round_number, provider_mode, timeout_s=None):
            await asyncio.sleep(30)
            return Take(seat=expert.seat, round_number=round_number, content="never")

        monkeypatch.setattr(ec, "_call_single", hang)

        takes = asyncio.run(
            call_experts(make_experts(2), "packet", 1, "mock", timeout_s=0.05)
        )

        assert len(takes) == 2
        for t in takes:
            assert t.status == TakeStatus.FAILED
            assert "timeout" in t.content

    def test_one_hung_expert_does_not_block_the_others(self, monkeypatch):
        """The healthy panel members' takes still come back."""
        original = ec._call_single

        async def hang_seat_2(expert, packet, round_number, provider_mode, timeout_s=None):
            if expert.seat == 2:
                await asyncio.sleep(30)
            return await original(expert, packet, round_number, provider_mode, timeout_s)

        monkeypatch.setattr(ec, "_call_single", hang_seat_2)

        takes = asyncio.run(
            call_experts(make_experts(3), "packet", 1, "mock", timeout_s=0.05)
        )

        by_seat = {t.seat: t for t in takes}
        assert by_seat[1].status == TakeStatus.KEPT
        assert by_seat[3].status == TakeStatus.KEPT
        assert by_seat[2].status == TakeStatus.FAILED

    def test_timeout_message_carries_no_alias(self):
        """C2 must hold on the timeout path too."""
        experts = [Expert(seat=1, alias="secret-alias", model="mock/test")]

        async def hang(expert, packet, round_number, provider_mode, timeout_s=None):
            await asyncio.sleep(30)

        original = ec._call_single
        ec._call_single = hang
        try:
            takes = asyncio.run(call_experts(experts, "p", 1, "mock", timeout_s=0.05))
        finally:
            ec._call_single = original

        assert "secret-alias" not in takes[0].content
        assert "Expert 1" in takes[0].content

    def test_timeout_none_disables_the_bound(self):
        takes = asyncio.run(call_experts(make_experts(1), "p", 1, "mock", timeout_s=None))
        assert takes[0].status == TakeStatus.KEPT

    def test_default_timeout_is_generous_enough_for_real_models(self):
        assert ec.DEFAULT_EXPERT_TIMEOUT_S >= 60

    def test_config_timeout_reaches_the_caller(self, monkeypatch):
        """The engine must actually pass config.expert_timeout_s through."""
        seen = {}

        async def spy(**kwargs):
            seen.update(kwargs)
            return []

        monkeypatch.setattr("conference_engine.round_manager.call_experts", spy)
        cfg = EngineConfig(panel=make_experts(2), provider_mode="mock",
                           expert_timeout_s=7.5)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        assert seen["timeout_s"] == 7.5

    def test_non_positive_config_timeout_means_unbounded(self, monkeypatch):
        seen = {}

        async def spy(**kwargs):
            seen.update(kwargs)
            return []

        monkeypatch.setattr("conference_engine.round_manager.call_experts", spy)
        cfg = EngineConfig(panel=make_experts(2), provider_mode="mock",
                           expert_timeout_s=0)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        assert seen["timeout_s"] is None


class TestErrorTakesAreNotOpinions:
    def test_provider_error_take_is_failed_not_kept(self, monkeypatch):
        async def boom(expert, packet, round_number, provider_mode, timeout_s=None):
            raise RuntimeError("provider 401")

        monkeypatch.setattr(ec, "_call_single", boom)

        takes = asyncio.run(call_experts(make_experts(1), "p", 1, "mock"))
        assert takes[0].status == TakeStatus.FAILED

    def test_curation_does_not_resurrect_a_failed_take(self):
        """The M4 defect: 'not excluded' silently meant 'kept'."""
        session = Session(prompt="p", experts=make_experts(2),
                          status=SessionStatus.ACTIVE)
        session.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="real take"),
            Take(seat=2, round_number=1,
                 content="[ERROR] Expert 2: provider error — RuntimeError",
                 status=TakeStatus.FAILED),
        ])]

        apply_curation(session, default_curation(1))

        by_seat = {t.seat: t for t in session.rounds[0].takes}
        assert by_seat[1].status == TakeStatus.KEPT
        assert by_seat[2].status == TakeStatus.FAILED

    def test_error_take_never_reaches_the_next_packet(self):
        """End of the chain: what the panel actually sees."""
        session = Session(prompt="p", experts=make_experts(2),
                          status=SessionStatus.ACTIVE, anonymity=True)
        session.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="a real contribution"),
            Take(seat=2, round_number=1,
                 content="[ERROR] Expert 2: provider error — RuntimeError",
                 status=TakeStatus.FAILED),
        ])]
        apply_curation(session, default_curation(1))

        pkt = build_packet(session, 2)
        assert "a real contribution" in pkt
        assert "[ERROR]" not in pkt
        assert "provider error" not in pkt

    def test_explicitly_excluding_a_failed_seat_is_harmless(self):
        session = Session(prompt="p", experts=make_experts(2),
                          status=SessionStatus.ACTIVE)
        session.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="real"),
            Take(seat=2, round_number=1, content="[ERROR] Expert 2: boom",
                 status=TakeStatus.FAILED),
        ])]
        apply_curation(session, CurationAction(round_number=1, exclude_seats=[2]))
        assert session.rounds[0].takes[1].status == TakeStatus.FAILED

    def test_failed_takes_are_countable(self):
        rnd = Round(number=1, takes=[
            Take(seat=1, content="ok"),
            Take(seat=2, content="[ERROR]", status=TakeStatus.FAILED),
        ])
        assert len(rnd.failed_takes) == 1
        assert len(rnd.kept_takes) == 1

    def test_failed_status_survives_persistence(self, tmp_path):
        """A FAILED take must not deserialize back into a KEPT one."""
        from conference_engine.session_store import SessionStore

        store = SessionStore(str(tmp_path / "s.db"))
        session = Session(prompt="p", experts=make_experts(1),
                          status=SessionStatus.ACTIVE)
        session.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="[ERROR] Expert 1: boom",
                 status=TakeStatus.FAILED),
        ])]
        store.save(session)
        loaded = store.load(session.id)
        assert loaded.rounds[0].takes[0].status == TakeStatus.FAILED
        store.close()


class TestWholePanelFailure:
    def test_round_with_every_expert_failed_produces_no_kept_takes(self, monkeypatch):
        """A total provider outage should not look like a successful round."""
        async def boom(expert, packet, round_number, provider_mode, timeout_s=None):
            raise RuntimeError("all providers down")

        monkeypatch.setattr(ec, "_call_single", boom)

        cfg = EngineConfig(panel=make_experts(3), provider_mode="mock")
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        rnd = asyncio.run(mgr.run_round(session))

        assert len(rnd.takes) == 3
        assert rnd.kept_takes == []
        assert len(rnd.failed_takes) == 3
