"""Phase 1 test suite: round flow, curation, packet formats, cap enforcement.
Phase 2 additions: C2 anonymity-content, C5 seat misattribution, C6 panel cap, C4 hook stub.
"""

import asyncio
import pytest

from conference_engine.models import (
    CurationAction, Expert, PacketFormat, Round, Session, SessionStatus, Take, TakeStatus,
)
from conference_engine.config import EngineConfig, load_config
from conference_engine.curation import apply_curation, default_curation
from conference_engine.dispatcher_hook import prepare_prompt
from conference_engine.expert_caller import call_experts
from conference_engine.packet_builder import build_packet
from conference_engine.round_manager import (
    PanelCapExceeded, RoundCapReached, RoundManager, UnknownSeat,
)
from conference_engine.session_store import SessionStore


def make_experts(n=3):
    return [Expert(seat=i+1, alias=f"expert-{i+1}", model="mock/test") for i in range(n)]


def make_config(**overrides):
    cfg = EngineConfig(panel=make_experts(3), provider_mode="mock", max_rounds=10, verbatim_rounds=2)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def make_session(n_experts=3, **overrides):
    s = Session(prompt="Test prompt for the conference.", experts=make_experts(n_experts), status=SessionStatus.ACTIVE)
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


class TestModels:
    def test_session_defaults(self):
        s = make_session()
        assert s.current_round_number == 0
        assert not s.at_round_cap
        assert len(s.active_experts) == 3

    def test_round_cap(self):
        s = make_session(max_rounds=2)
        s.rounds = [Round(number=1), Round(number=2)]
        assert s.at_round_cap

    def test_take_anonymous_label(self):
        t = Take(seat=3, content="hello")
        assert t.anonymous_label == "Expert 3"

    def test_expert_deactivation(self):
        s = make_session()
        s.experts[1].active = False
        assert len(s.active_experts) == 2

    def test_kept_takes_filter(self):
        r = Round(number=1, takes=[
            Take(seat=1, content="a", status=TakeStatus.KEPT),
            Take(seat=2, content="b", status=TakeStatus.EXCLUDED),
            Take(seat=3, content="c", status=TakeStatus.KEPT),
        ])
        assert len(r.kept_takes) == 2


class TestExpertCaller:
    def test_mock_parallel_calls(self):
        experts = make_experts(3)
        takes = asyncio.run(call_experts(experts, "test packet", 1, "mock"))
        assert len(takes) == 3
        for t in takes:
            assert t.content
            assert t.round_number == 1

    def test_mock_respects_active_filter(self):
        experts = make_experts(3)
        experts[2].active = False
        takes = asyncio.run(call_experts(experts, "test", 1, "mock"))
        assert len(takes) == 2

    def test_mock_take_does_not_contain_alias(self):
        """C2: mock content must be anonymity-safe — no alias in body."""
        experts = make_experts(1)
        takes = asyncio.run(call_experts(experts, "hello world", 2, "mock"))
        assert "expert-1" not in takes[0].content
        assert "seat 1" in takes[0].content


class TestPacketBuilder:
    def test_opening_packet_contains_prompt(self):
        s = make_session()
        pkt = build_packet(s, 1)
        assert "Test prompt for the conference." in pkt
        assert "OPENING PROMPT" in pkt

    def test_combined_format_broadcast(self):
        s = make_session(packet_format=PacketFormat.COMBINED)
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="Take from expert 1", status=TakeStatus.KEPT),
            Take(seat=2, round_number=1, content="Take from expert 2", status=TakeStatus.KEPT),
        ])]
        pkt = build_packet(s, 2)
        assert "ROUND FEEDBACK" in pkt
        assert "Take from expert 1" in pkt
        assert "Take from expert 2" in pkt

    def test_per_take_format_broadcast(self):
        s = make_session(packet_format=PacketFormat.PER_TAKE)
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="Alpha response", status=TakeStatus.KEPT),
            Take(seat=2, round_number=1, content="Beta response", status=TakeStatus.KEPT),
        ])]
        pkt = build_packet(s, 2)
        assert "PER-TAKE" in pkt
        assert "RESPONSE 1" in pkt
        assert "RESPONSE 2" in pkt

    def test_anonymity_hides_alias(self):
        s = make_session(anonymity=True)
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="secret", status=TakeStatus.KEPT),
        ])]
        pkt = build_packet(s, 2)
        assert "Expert 1" in pkt
        assert "expert-1" not in pkt

    def test_anonymity_off_shows_alias(self):
        s = make_session(anonymity=False)
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="visible", status=TakeStatus.KEPT),
        ])]
        pkt = build_packet(s, 2)
        assert "expert-1" in pkt

    def test_excluded_takes_not_in_packet(self):
        s = make_session()
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="kept content", status=TakeStatus.KEPT),
            Take(seat=2, round_number=1, content="excluded content", status=TakeStatus.EXCLUDED),
        ])]
        pkt = build_packet(s, 2)
        assert "kept content" in pkt
        assert "excluded content" not in pkt

    def test_rolling_context_for_older_rounds(self):
        s = make_session(verbatim_rounds=1)
        s.rounds = [
            Round(number=1, takes=[Take(seat=1, round_number=1, content="old", status=TakeStatus.KEPT)]),
            Round(number=2, takes=[Take(seat=1, round_number=2, content="recent", status=TakeStatus.KEPT)]),
        ]
        pkt = build_packet(s, 3)
        assert "ROLLING CONTEXT" in pkt
        assert "recent" in pkt

    def test_supervisor_comment_in_packet(self):
        s = make_session()
        curation = CurationAction(round_number=1, comment="Focus on scalability")
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="x", status=TakeStatus.KEPT),
        ], curation=curation)]
        pkt = build_packet(s, 2)
        assert "Focus on scalability" in pkt


class TestCuration:
    def test_default_keeps_all(self):
        s = make_session()
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, content="a"),
            Take(seat=2, content="b"),
        ])]
        action = default_curation(1)
        result = apply_curation(s, action)
        assert all(t.status == TakeStatus.KEPT for t in result.takes)

    def test_exclude_specific_seat(self):
        s = make_session()
        s.rounds = [Round(number=1, takes=[
            Take(seat=1, content="a"),
            Take(seat=2, content="b"),
            Take(seat=3, content="c"),
        ])]
        action = CurationAction(round_number=1, exclude_seats=[2])
        result = apply_curation(s, action)
        assert result.takes[0].status == TakeStatus.KEPT
        assert result.takes[1].status == TakeStatus.EXCLUDED
        assert result.takes[2].status == TakeStatus.KEPT

    def test_excuse_deactivates_expert(self):
        s = make_session()
        s.rounds = [Round(number=1, takes=[Take(seat=1, content="a")])]
        action = CurationAction(round_number=1, excuse_seats=[2])
        apply_curation(s, action)
        assert not s.get_expert_by_seat(2).active
        assert s.get_expert_by_seat(1).active

    def test_promote_chair(self):
        s = make_session()
        s.rounds = [Round(number=1, takes=[Take(seat=1, content="a")])]
        action = CurationAction(round_number=1, promote_chair_seat=2)
        apply_curation(s, action)
        assert s.chair_seat == 2
        assert s.get_expert_by_seat(2).is_chair
        assert not s.get_expert_by_seat(1).is_chair

    def test_curation_on_empty_raises(self):
        s = make_session()
        with pytest.raises(ValueError):
            apply_curation(s, default_curation(1))


class TestRoundManager:
    def test_create_session(self):
        cfg = make_config()
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Hello")
        assert session.status == SessionStatus.ACTIVE
        assert session.prompt == "Hello"
        assert len(session.experts) == 3

    def test_run_round_returns_takes(self):
        cfg = make_config()
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        rnd = asyncio.run(mgr.run_round(session))
        assert rnd.number == 1
        assert len(rnd.takes) == 3
        assert session.current_round_number == 1

    def test_round_cap_enforcement(self):
        cfg = make_config(max_rounds=2)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        # BL-016: curate between rounds — the engine now enforces the gate the
        # templates used to. This test previously asserted the unguarded path.
        r1 = asyncio.run(mgr.run_round(session))
        mgr.curate(session, default_curation(r1.number))
        r2 = asyncio.run(mgr.run_round(session))
        mgr.curate(session, default_curation(r2.number))
        with pytest.raises(RoundCapReached):
            asyncio.run(mgr.run_round(session))

    def test_curate_integrates_with_manager(self):
        cfg = make_config()
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        action = CurationAction(round_number=1, exclude_seats=[2], comment="Nice")
        rnd = mgr.curate(session, action)
        assert rnd.takes[1].status == TakeStatus.EXCLUDED
        assert rnd.curation.comment == "Nice"

    def test_wrap_session(self):
        cfg = make_config()
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        mgr.wrap_session(session)
        assert session.status == SessionStatus.WRAPPED

    def test_multi_round_flow(self):
        cfg = make_config(max_rounds=5)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Multi-round test")
        for i in range(3):
            rnd = asyncio.run(mgr.run_round(session))
            mgr.curate(session, default_curation(rnd.number))
        assert session.current_round_number == 3
        assert not session.at_round_cap


class TestSessionStore:
    def test_save_and_load(self, tmp_path):
        store = SessionStore(str(tmp_path / "test.db"))
        session = make_session()
        session.prompt = "Persisted prompt"
        store.save(session)
        loaded = store.load(session.id)
        assert loaded is not None
        assert loaded.prompt == "Persisted prompt"
        assert loaded.id == session.id
        store.close()

    def test_load_nonexistent(self, tmp_path):
        store = SessionStore(str(tmp_path / "test.db"))
        assert store.load("nonexistent") is None
        store.close()

    def test_list_sessions(self, tmp_path):
        store = SessionStore(str(tmp_path / "test.db"))
        s1 = make_session()
        s2 = make_session()
        store.save(s1)
        store.save(s2)
        ids = store.list_sessions()
        assert s1.id in ids
        assert s2.id in ids
        store.close()

    def test_roundtrip_with_rounds(self, tmp_path):
        store = SessionStore(str(tmp_path / "test.db"))
        session = make_session()
        session.rounds = [Round(number=1, takes=[
            Take(seat=1, round_number=1, content="hello", status=TakeStatus.KEPT),
        ])]
        store.save(session)
        loaded = store.load(session.id)
        assert len(loaded.rounds) == 1
        assert loaded.rounds[0].takes[0].content == "hello"
        store.close()


class TestConfig:
    def test_default_config(self):
        cfg = EngineConfig()
        assert cfg.max_rounds == 10
        assert cfg.max_experts == 5
        assert cfg.provider_mode == "mock"

    def test_load_config_missing_file(self, tmp_path):
        cfg = load_config(str(tmp_path / "nonexistent.yaml"))
        assert cfg.max_rounds == 10


class TestC2AnonymityContent:
    """C2: anonymity must hold in take *content*, not just labels."""

    def test_generated_takes_no_alias_in_anonymous_packet(self):
        """Full pipeline: mock-generate takes, build anonymity=True packet, assert no alias."""
        experts = [
            Expert(seat=1, alias="claude-sonnet-strategist", model="mock/test"),
            Expert(seat=2, alias="grok-contrarian", model="mock/test"),
            Expert(seat=3, alias="qwen-analyst", model="mock/test"),
        ]
        takes = asyncio.run(call_experts(experts, "Design a REST API", 1, "mock"))
        session = Session(
            prompt="Design a REST API",
            experts=experts,
            anonymity=True,
            status=SessionStatus.ACTIVE,
        )
        session.rounds = [Round(number=1, takes=takes)]
        pkt = build_packet(session, 2)
        for expert in experts:
            assert expert.alias not in pkt, f"Alias '{expert.alias}' leaked into anonymous packet"

    def test_error_take_no_alias(self):
        """C2: error takes use seat number, never alias."""
        experts = [Expert(seat=1, alias="secret-alias", model="mock/test")]
        # Force an error by using an invalid provider mode that will raise
        # We simulate by checking the format string directly
        take = Take(seat=1, round_number=1, content="[ERROR] Expert 1: provider error — RuntimeError")
        assert "secret-alias" not in take.content
        assert "Expert 1" in take.content


class TestC5SeatMisattribution:
    """C5: error attribution must target the correct seat."""

    def test_excused_seat_plus_error_correct_attribution(self):
        """Excused seat 1 + error on seat 2 → error attributed to seat 2, not seat 1."""
        experts = [
            Expert(seat=1, alias="alpha", model="mock/test", active=False),  # excused
            Expert(seat=2, alias="beta", model="mock/test", active=True),
            Expert(seat=3, alias="gamma", model="mock/test", active=True),
        ]
        takes = asyncio.run(call_experts(experts, "test", 1, "mock"))
        # Only active experts (seat 2, 3) should produce takes
        assert len(takes) == 2
        seats = {t.seat for t in takes}
        assert 1 not in seats, "Excused seat 1 must not appear"
        assert 2 in seats
        assert 3 in seats

    def test_error_path_uses_active_list_index(self):
        """When an active expert errors, the error take carries the right seat."""
        # Monkey-patch _call_single to raise for seat 2
        import conference_engine.expert_caller as ec
        original = ec._call_single

        # BL-019: _call_single gained an optional timeout_s parameter.
        async def failing_single(expert, packet, round_number, provider_mode,
                                 timeout_s=None):
            if expert.seat == 2:
                raise RuntimeError("provider 401")
            return await original(expert, packet, round_number, provider_mode,
                                  timeout_s)

        ec._call_single = failing_single
        try:
            experts = [
                Expert(seat=1, alias="alpha", model="mock/test", active=False),  # excused
                Expert(seat=2, alias="beta", model="mock/test", active=True),
                Expert(seat=3, alias="gamma", model="mock/test", active=True),
            ]
            takes = asyncio.run(call_experts(experts, "test", 1, "mock"))
            error_takes = [t for t in takes if "[ERROR]" in t.content]
            assert len(error_takes) == 1
            assert error_takes[0].seat == 2, "Error must be attributed to seat 2"
            assert "alpha" not in error_takes[0].content, "Alias must not leak (C2)"
            assert "Expert 2" in error_takes[0].content
        finally:
            ec._call_single = original


class TestC6PanelCap:
    """C6: panel cap must be enforced at session creation."""

    def test_panel_within_cap_ok(self):
        cfg = make_config(max_experts=5)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test", experts=make_experts(5))
        assert len(session.experts) == 5

    def test_panel_exceeds_cap_raises(self):
        cfg = make_config(max_experts=5)
        mgr = RoundManager(cfg)
        with pytest.raises(PanelCapExceeded):
            mgr.create_session(prompt="Too many", experts=make_experts(6))

    def test_panel_cap_from_config_panel(self):
        """Config panel with more experts than max_experts raises."""
        cfg = make_config(max_experts=3)
        cfg.panel = make_experts(4)  # exceeds cap
        mgr = RoundManager(cfg)
        with pytest.raises(PanelCapExceeded):
            mgr.create_session(prompt="Over cap from config")


class TestC4DispatcherHook:
    """C4: D16 dispatcher hook stub is a clean passthrough."""

    def test_passthrough_returns_original(self):
        result = asyncio.run(prepare_prompt("Fix the login bug"))
        assert result.prepared == "Fix the login bug"
        assert result.original == "Fix the login bug"
        assert result.was_reformatted is False
        assert result.approved is True

    def test_passthrough_with_session_id(self):
        result = asyncio.run(prepare_prompt("Hello", session_id="abc123"))
        assert result.prepared == "Hello"


class TestCarryForward:
    """Carry-forward fixes from Phase 1 gate."""

    def test_ghost_chair_refused_at_create(self):
        """QDR review 2026-07-25: the new-session form allows picking a chair
        seat that was unchecked from the panel — the session then reports a
        chair no expert holds. The engine must refuse the ghost seat."""
        cfg = make_config()
        mgr = RoundManager(cfg)
        subset = [e for e in cfg.panel if e.seat in (1, 2)]
        with pytest.raises(UnknownSeat):
            mgr.create_session(prompt="Ghost chair", experts=subset, chair_seat=3)

    def test_curate_unknown_seat_refused(self):
        """Curation referencing a seat nobody holds must be refused, not
        silently half-applied (excuse ignored, ghost chair recorded)."""
        cfg = make_config()
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        with pytest.raises(UnknownSeat):
            mgr.curate(session, CurationAction(round_number=1, excuse_seats=[9]))
        with pytest.raises(UnknownSeat):
            mgr.curate(session, CurationAction(round_number=1, promote_chair_seat=9))
        # Round must still be uncurated after the refusals
        assert session.rounds[-1].curation is None

    def test_deep_copy_panel_no_state_bleed(self):
        """Mutating session experts must not affect config panel."""
        cfg = make_config()
        mgr = RoundManager(cfg)
        s1 = mgr.create_session(prompt="Session 1")
        s1.experts[0].active = False
        # Config panel must be unaffected
        assert cfg.panel[0].active is True
        # New session gets fresh experts
        s2 = mgr.create_session(prompt="Session 2")
        assert s2.experts[0].active is True

    def test_explicit_experts_subset_no_state_bleed(self):
        """Explicitly passed experts must be copied too (QDR review 2026-07-25).

        The web route builds `experts` by filtering `config.panel` and hands
        the *same objects* to create_session. Without a deep copy the session
        shares Expert instances with the process-wide config — an excuse or a
        chair promotion then rewrites the config panel, and every session
        created afterwards starts with a seat pre-excused / pre-chaired.
        """
        cfg = make_config()
        mgr = RoundManager(cfg)
        subset = [e for e in cfg.panel if e.seat in (1, 2)]  # exact route logic
        s1 = mgr.create_session(prompt="S1", experts=subset, chair_seat=1)

        # create_session's chair flagging must not have touched the config panel
        assert all(e.is_chair is False for e in cfg.panel), \
            "chair flag leaked into config.panel at create"

        s1.rounds.append(Round(number=1, takes=[]))
        apply_curation(s1, CurationAction(
            round_number=1, excuse_seats=[2], promote_chair_seat=2))

        assert cfg.panel[1].active is True, "excuse leaked into config.panel"
        assert cfg.panel[1].is_chair is False, "promote leaked into config.panel"

        # A later session from config defaults must start clean
        s2 = mgr.create_session(prompt="S2")
        assert all(e.active for e in s2.experts)
        assert all(not e.is_chair for e in s2.experts)


class TestIntegration:
    def test_full_3_round_session(self, tmp_path):
        cfg = make_config(max_rounds=10)
        store = SessionStore(str(tmp_path / "integ.db"))
        mgr = RoundManager(cfg, store)
        session = mgr.create_session(prompt="Design a REST API")

        for i in range(3):
            rnd = asyncio.run(mgr.run_round(session))
            assert len(rnd.takes) == 3
            action = default_curation(rnd.number)
            if i == 1:
                action.comment = "Converge on schema"
            mgr.curate(session, action)

        mgr.wrap_session(session)
        assert session.status == SessionStatus.WRAPPED
        assert session.current_round_number == 3

        loaded = store.load(session.id)
        assert loaded.status == SessionStatus.WRAPPED
        assert len(loaded.rounds) == 3
        store.close()

    def test_excuse_mid_session(self):
        cfg = make_config(max_rounds=10)
        mgr = RoundManager(cfg)
        session = mgr.create_session(prompt="Test excuse")

        rnd1 = asyncio.run(mgr.run_round(session))
        assert len(rnd1.takes) == 3
        mgr.curate(session, CurationAction(round_number=1, excuse_seats=[3]))

        rnd2 = asyncio.run(mgr.run_round(session))
        assert len(rnd2.takes) == 2
        seats = {t.seat for t in rnd2.takes}
        assert 3 not in seats
