"""BL-016 / H1 — session lifecycle invariants enforced in the ENGINE.

Before this fix `RoundManager.run_round` checked only the round cap: the CLI or
any future API could run rounds on a wrapped session, run a second round without
curating the first, and re-curate a round silently overwriting the supervisor's
applied curation. The web templates hid this; the engine did not enforce it.

Every test in this module fails against main @ 2fe9a04 and passes after the fix.
"""

import asyncio

import pytest

from conference_engine.config import EngineConfig
from conference_engine.curation import default_curation
from conference_engine.models import CurationAction, Expert, SessionStatus
from conference_engine.round_manager import (
    AlreadyCurated,
    CurationRequired,
    LifecycleError,
    NoRoundToCurate,
    RoundCapReached,
    RoundManager,
    SessionNotActive,
)


def make_config(**overrides):
    panel = [Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test") for i in range(3)]
    cfg = EngineConfig(panel=panel, provider_mode="mock", max_rounds=10, verbatim_rounds=2)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def make_manager(**overrides):
    return RoundManager(make_config(**overrides))


class TestRunRoundRequiresActive:
    """Invariant 1 — rounds only run on an ACTIVE session."""

    def test_run_round_on_wrapped_session_raises(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        mgr.wrap_session(session)
        with pytest.raises(SessionNotActive):
            asyncio.run(mgr.run_round(session))

    def test_run_round_on_summarizing_session_raises(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        mgr.request_summary(session)
        with pytest.raises(SessionNotActive):
            asyncio.run(mgr.run_round(session))

    def test_wrapped_session_burns_no_expert_calls(self):
        """The guard must fire before call_experts — a refused round costs nothing."""
        import conference_engine.round_manager as rm

        calls = []
        original = rm.call_experts

        async def counting_call_experts(**kwargs):
            calls.append(kwargs)
            return await original(**kwargs)

        rm.call_experts = counting_call_experts
        try:
            mgr = make_manager()
            session = mgr.create_session(prompt="Test")
            mgr.wrap_session(session)
            with pytest.raises(SessionNotActive):
                asyncio.run(mgr.run_round(session))
            assert calls == [], "Refused round must not call any provider"
        finally:
            rm.call_experts = original


class TestRunRoundRequiresCuration:
    """Invariant 2 — the previous round must be curated before the next starts."""

    def test_second_round_without_curation_raises(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        with pytest.raises(CurationRequired):
            asyncio.run(mgr.run_round(session))
        assert session.current_round_number == 1, "Refused round must not be appended"

    def test_happy_path_round_curate_round(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        r1 = asyncio.run(mgr.run_round(session))
        mgr.curate(session, default_curation(r1.number))
        r2 = asyncio.run(mgr.run_round(session))
        assert r2.number == 2
        assert session.current_round_number == 2

    def test_round_cap_still_takes_precedence(self):
        """At the cap the caller hears 'wrap the session', not 'curate first'."""
        mgr = make_manager(max_rounds=2)
        session = mgr.create_session(prompt="Test")
        r1 = asyncio.run(mgr.run_round(session))
        mgr.curate(session, default_curation(r1.number))
        asyncio.run(mgr.run_round(session))
        with pytest.raises(RoundCapReached):
            asyncio.run(mgr.run_round(session))


class TestCurateGuards:
    """Invariants 3 and 4 — curation needs an active session and a fresh round."""

    def test_curate_without_rounds_raises(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        with pytest.raises(NoRoundToCurate):
            mgr.curate(session, default_curation(1))

    def test_curate_on_wrapped_session_raises(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        mgr.wrap_session(session)
        with pytest.raises(SessionNotActive):
            mgr.curate(session, default_curation(1))

    def test_double_curate_raises(self):
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        mgr.curate(session, CurationAction(round_number=1, comment="first"))
        with pytest.raises(AlreadyCurated):
            mgr.curate(session, CurationAction(round_number=1, comment="second"))

    def test_double_curate_does_not_overwrite(self):
        """M10: the refused second curation must leave the first one intact."""
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        mgr.curate(session, CurationAction(round_number=1, comment="supervisor note"))
        with pytest.raises(AlreadyCurated):
            mgr.curate(session, CurationAction(round_number=1, comment="clobbered"))
        assert session.rounds[0].curation.comment == "supervisor note"

    def test_explicit_recurate_allowed(self):
        """An explicit supervisor edit is still possible — it just cannot be silent."""
        mgr = make_manager()
        session = mgr.create_session(prompt="Test")
        asyncio.run(mgr.run_round(session))
        mgr.curate(session, CurationAction(round_number=1, comment="first"))
        mgr.curate(
            session,
            CurationAction(round_number=1, comment="revised"),
            allow_recurate=True,
        )
        assert session.rounds[0].curation.comment == "revised"


class TestExceptionHierarchy:
    """Callers that only care 'the engine refused' can catch one type."""

    def test_all_lifecycle_errors_share_a_base(self):
        for exc in (SessionNotActive, CurationRequired, AlreadyCurated, NoRoundToCurate):
            assert issubclass(exc, LifecycleError)

    def test_round_cap_is_not_a_lifecycle_error(self):
        """RoundCapReached predates this and keeps its own handling in the routes."""
        assert not issubclass(RoundCapReached, LifecycleError)
