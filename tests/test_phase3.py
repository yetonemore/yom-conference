"""Phase 3 test suite — Stenographer.

Covers: attribution map (stable under excuse/promote), verbatim attributed
transcript, D4 minutes compression, decisions log, filesystem write with
Policy-50 filenames, RoundManager auto-write on wrap, and the guarantee that
the stenographer only writes files (never runs git).
"""

import asyncio

import pytest

from conference_engine.config import EngineConfig
from conference_engine.curation import apply_curation
from conference_engine.models import (
    CurationAction,
    Expert,
    Round,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.round_manager import RoundManager
from conference_engine.session_store import SessionStore
from conference_engine.stenographer import (
    Stenographer,
    artifact_stem,
    build_attribution_map,
    build_decisions,
    build_minutes,
    build_transcript,
)


def make_experts(n=3):
    return [Expert(seat=i + 1, alias=f"expert-{i + 1}", model=f"prov/model-{i + 1}") for i in range(n)]


def build_multiround_session(rounds=5):
    """A 5-round session with excuse + promote events, deterministic content."""
    s = Session(
        prompt="How should we architect a REST API for a todo app?",
        experts=make_experts(3),
        status=SessionStatus.ACTIVE,
        anonymity=True,
        verbatim_rounds=2,
        created_at="2026-07-24T09:30:00+00:00",
    )
    for n in range(1, rounds + 1):
        takes = []
        for e in s.active_experts:
            takes.append(Take(
                seat=e.seat,
                round_number=n,
                content=f"Round {n} take from seat {e.seat}: consider trade-off {n}.",
            ))
        rnd = Round(number=n, takes=takes)
        s.rounds.append(rnd)

        action = CurationAction(round_number=n)
        if n == 1:
            action.comment = "Good diversity. Converge on schema design."
        if n == 2:
            action.excuse_seats = [3]          # excuse seat 3 at round 2
            action.exclude_seats = [2]         # exclude seat 2's take this round
        if n == 3:
            action.promote_chair_seat = 1      # promote seat 1 to chair at round 3
        apply_curation(s, action)
    return s


class TestAttributionMap:
    def test_lists_all_seats_with_anon_label_and_author(self):
        s = build_multiround_session()
        out = build_attribution_map(s)
        # both the anonymous label AND the real author appear (auditable map)
        assert "Expert 1" in out
        assert "expert-1" in out
        assert "prov/model-1" in out
        for seat in (1, 2, 3):
            assert f"| {seat} |" in out

    def test_stable_under_excuse_and_promote(self):
        s = build_multiround_session()
        out = build_attribution_map(s)
        # excused seat 3 shows as excused; promoted seat 1 shows as chair
        assert "excused" in out
        # events section records both, attributed
        assert "seat 3 (expert-3) excused" in out
        assert "seat 1 (expert-1) promoted to chair" in out

    def test_anon_label_bound_to_seat_not_activity(self):
        s = build_multiround_session()
        # seat 3 excused, but its number↔author line is still present and correct
        out = build_attribution_map(s)
        assert "| 3 | Expert 3 | expert-3 |" in out


class TestTranscript:
    def test_verbatim_and_attributed(self):
        s = build_multiround_session()
        out = build_transcript(s)
        # attributed by alias + seat, full verbatim content present
        assert "expert-1 (seat 1)" in out
        assert "Round 1 take from seat 1" in out
        # kept/excluded status surfaced
        assert "KEPT" in out
        assert "EXCLUDED" in out

    def test_records_supervisor_directives(self):
        s = build_multiround_session()
        out = build_transcript(s)
        assert "Converge on schema design" in out
        assert "**Chair promoted:** seat 1 (expert-1)" in out

    def test_failed_take_labelled_failed_not_excluded(self):
        """BL-023 follow-through (QDR review 2026-07-25).

        The minutes stopped counting provider failures as exclusions
        (e09343a), but the transcript's status label still collapsed FAILED
        into EXCLUDED — recording a provider timeout as a supervisor
        judgement in the durable record.
        """
        s = build_multiround_session(rounds=1)
        s.rounds[0].takes.append(Take(
            seat=2, round_number=1,
            content="[ERROR] Expert 2: provider timeout after 120s",
            status=TakeStatus.FAILED,
        ))
        out = build_transcript(s)
        assert "expert-2 (seat 2) — FAILED" in out
        assert "expert-2 (seat 2) — EXCLUDED" not in out


class TestMinutesCompression:
    def test_older_rounds_summarized_recent_verbatim(self):
        s = build_multiround_session(rounds=5)  # verbatim_rounds=2 → rounds 1-3 older
        out = build_minutes(s)
        assert "Earlier rounds (summarized)" in out
        assert "Recent rounds (verbatim window)" in out
        # older summary is one-line kept/excluded counts
        assert "Round 1:" in out and "kept" in out
        # recent window includes rounds 4 and 5 headers
        assert "### Round 4" in out
        assert "### Round 5" in out

    def test_verbatim_zero_all_summarized(self):
        s = build_multiround_session(rounds=3)
        s.verbatim_rounds = 0
        out = build_minutes(s)
        assert "Earlier rounds (summarized)" in out
        assert "Recent rounds (verbatim window)" not in out


class TestDecisions:
    def test_logs_events_and_final_status(self):
        s = build_multiround_session()
        s.status = SessionStatus.WRAPPED
        out = build_decisions(s)
        assert "excused" in out
        assert "promoted to chair" in out
        assert "Converge on schema design" in out
        assert "wrapped" in out


class TestFilenames:
    def test_policy50_stem(self):
        s = build_multiround_session()
        stem = artifact_stem(s, machine="local")
        # Session_<id>_<machine>_YYYY-MM-DD_HHMM
        assert stem.startswith(f"Session_{s.id}_local_2026-07-24_0930")


class TestWrite:
    def test_writes_four_files(self, tmp_path):
        s = build_multiround_session()
        steno = Stenographer(str(tmp_path), machine="local")
        written = steno.write(s)
        assert set(written) == {"transcript", "minutes", "decisions", "attribution"}
        for path in written.values():
            assert path.exists()
            assert path.read_text(encoding="utf-8").strip()

    def test_rewrite_overwrites_same_files(self, tmp_path):
        s = build_multiround_session()
        steno = Stenographer(str(tmp_path), machine="local")
        steno.write(s)
        steno.write(s)
        # stable filenames → no duplicate accumulation (4 files only)
        assert len(list(tmp_path.glob("*.md"))) == 4

    def test_no_git_side_effects(self, tmp_path):
        # stenographer writes into an isolated dir with no .git — must not fail
        s = build_multiround_session()
        steno = Stenographer(str(tmp_path))
        steno.write(s)
        assert not (tmp_path / ".git").exists()


class TestRoundManagerIntegration:
    def test_wrap_writes_artifacts(self, tmp_path):
        cfg = EngineConfig(panel=make_experts(3), provider_mode="mock", max_rounds=5)
        store = SessionStore(str(tmp_path / "sessions" / "test.db"))
        steno = Stenographer(str(tmp_path / "artifacts"), machine="local")
        manager = RoundManager(cfg, store, stenographer=steno)
        session = manager.create_session(prompt="Test wrap writes minutes")

        async def _rounds():
            for _ in range(3):
                await manager.run_round(session)
                manager.curate(session, CurationAction(round_number=session.current_round_number))

        asyncio.run(_rounds())
        manager.wrap_session(session)

        files = list((tmp_path / "artifacts").glob("*.md"))
        assert len(files) == 4
        store.close()

    def test_write_artifacts_noop_without_stenographer(self, tmp_path):
        cfg = EngineConfig(panel=make_experts(2), provider_mode="mock")
        store = SessionStore(str(tmp_path / "sessions" / "test.db"))
        manager = RoundManager(cfg, store)  # no stenographer
        session = manager.create_session(prompt="No steno")
        assert manager.write_artifacts(session) == {}
        store.close()
