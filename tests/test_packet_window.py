"""BL-017 / H2 — the D4 verbatim window must actually carry N rounds.

`verbatim_rounds=2` promised experts the last two rounds in full. The builder
pulled bodies from `session.rounds[-1]` only, and `_build_context_section`
returned "" whenever `total_rounds <= verbatim_rounds` — so with two rounds on
record, round 1 appeared **nowhere at all**: not verbatim, not even as a count
line. With three rounds it appeared only as "Round 1: N responses kept."

Every test in TestVerbatimWindowCarriesNRounds fails against main @ 9b7c4c3.
"""

import pytest

from conference_engine.models import (
    CurationAction,
    Expert,
    PacketFormat,
    Round,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.packet_builder import build_packet


def make_session(n_rounds: int, verbatim_rounds: int = 2, **overrides) -> Session:
    """Session with n_rounds of curated, kept takes carrying identifiable text."""
    session = Session(
        prompt="Design the thing.",
        experts=[Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test")
                 for i in range(2)],
        status=SessionStatus.ACTIVE,
        verbatim_rounds=verbatim_rounds,
        anonymity=True,
    )
    for k, v in overrides.items():
        setattr(session, k, v)

    for n in range(1, n_rounds + 1):
        session.rounds.append(Round(
            number=n,
            takes=[
                Take(seat=1, round_number=n, content=f"BODY-R{n}-S1",
                     status=TakeStatus.KEPT),
                Take(seat=2, round_number=n, content=f"BODY-R{n}-S2",
                     status=TakeStatus.KEPT),
            ],
            curation=CurationAction(round_number=n, comment=f"NOTE-R{n}"),
        ))
    return session


class TestVerbatimWindowCarriesNRounds:
    """The core H2 defect: N=2 never yielded two full rounds."""

    def test_two_rounds_both_verbatim(self):
        """verbatim_rounds=2 with 2 rounds on record → both bodies present."""
        pkt = build_packet(make_session(2, verbatim_rounds=2), 3)
        assert "BODY-R2-S1" in pkt
        assert "BODY-R1-S1" in pkt, "Round 1 body missing — the H2 bug"

    def test_three_rounds_last_two_verbatim_first_summarized(self):
        pkt = build_packet(make_session(3, verbatim_rounds=2), 4)
        assert "BODY-R3-S1" in pkt
        assert "BODY-R2-S1" in pkt
        assert "BODY-R1-S1" not in pkt, "Round 1 fell out of the window"
        assert "Round 1: 2 responses kept." in pkt, "…so it must appear as a count"

    def test_verbatim_one_keeps_only_latest(self):
        pkt = build_packet(make_session(3, verbatim_rounds=1), 4)
        assert "BODY-R3-S1" in pkt
        assert "BODY-R2-S1" not in pkt
        assert "Round 2: 2 responses kept." in pkt

    def test_verbatim_three_carries_three(self):
        pkt = build_packet(make_session(3, verbatim_rounds=3), 4)
        for n in (1, 2, 3):
            assert f"BODY-R{n}-S1" in pkt

    def test_verbatim_zero_carries_no_bodies(self):
        pkt = build_packet(make_session(3, verbatim_rounds=0), 4)
        for n in (1, 2, 3):
            assert f"BODY-R{n}-S1" not in pkt
            assert f"Round {n}: 2 responses kept." in pkt

    def test_window_larger_than_history_is_safe(self):
        pkt = build_packet(make_session(2, verbatim_rounds=5), 3)
        assert "BODY-R1-S1" in pkt
        assert "BODY-R2-S1" in pkt
        assert "ROLLING CONTEXT" not in pkt


class TestSupervisorNotesFollowTheirRound:
    def test_latest_directive_is_prominent(self):
        pkt = build_packet(make_session(2, verbatim_rounds=2), 3)
        assert "[Supervisor comment]: NOTE-R2" in pkt

    def test_earlier_verbatim_round_keeps_its_note(self):
        """R1's directive must not be silently dropped just because R2 has one."""
        pkt = build_packet(make_session(2, verbatim_rounds=2), 3)
        assert "[Supervisor note on round 1]: NOTE-R1" in pkt

    def test_summarized_round_note_survives_as_context(self):
        pkt = build_packet(make_session(3, verbatim_rounds=2), 4)
        assert "Supervisor note: NOTE-R1" in pkt


class TestRoundAttributionInWindow:
    def test_rounds_are_labelled(self):
        """Two rounds of bodies are useless if the expert can't tell them apart."""
        pkt = build_packet(make_session(2, verbatim_rounds=2), 3)
        assert "--- Round 1 ---" in pkt
        assert "--- Round 2 ---" in pkt

    def test_excluded_takes_still_never_broadcast(self):
        session = make_session(2, verbatim_rounds=2)
        session.rounds[0].takes[0].status = TakeStatus.EXCLUDED
        pkt = build_packet(session, 3)
        assert "BODY-R1-S1" not in pkt
        assert "BODY-R1-S2" in pkt

    def test_anonymity_holds_across_the_whole_window(self):
        """C2 must not regress on the newly-included older rounds."""
        session = make_session(3, verbatim_rounds=3, anonymity=True)
        pkt = build_packet(session, 4)
        for expert in session.experts:
            assert expert.alias not in pkt
        assert "Expert 1" in pkt


class TestPerTakeFormatWindow:
    def test_per_take_numbers_only_the_latest_round(self):
        session = make_session(2, verbatim_rounds=2,
                               packet_format=PacketFormat.PER_TAKE)
        pkt = build_packet(session, 3)
        assert "RESPONSE 1" in pkt and "RESPONSE 2" in pkt
        assert "RESPONSE 3" not in pkt, "Only the closed round gets numbered items"

    def test_per_take_still_carries_earlier_window_rounds(self):
        session = make_session(2, verbatim_rounds=2,
                               packet_format=PacketFormat.PER_TAKE)
        pkt = build_packet(session, 3)
        assert "EARLIER ROUNDS IN WINDOW" in pkt
        assert "BODY-R1-S1" in pkt

    def test_per_take_summarizes_rounds_outside_window(self):
        session = make_session(3, verbatim_rounds=2,
                               packet_format=PacketFormat.PER_TAKE)
        pkt = build_packet(session, 4)
        assert "BODY-R1-S1" not in pkt
        assert "Round 1: 2 responses kept." in pkt


class TestWindowIsSharedWithStenographer:
    """One definition of "last N" — H2 was the two disagreeing."""

    def test_context_window_split(self):
        session = make_session(5, verbatim_rounds=2)
        older, verbatim = session.context_window()
        assert [r.number for r in older] == [1, 2, 3]
        assert [r.number for r in verbatim] == [4, 5]

    def test_minutes_and_packet_agree_on_the_window(self):
        from conference_engine.stenographer import build_minutes

        session = make_session(4, verbatim_rounds=2)
        pkt = build_packet(session, 5)
        minutes = build_minutes(session)

        # Round 4 is in both verbatim views; round 1 is summarized in both.
        assert "BODY-R4-S1" in pkt and "BODY-R4-S1" in minutes
        assert "BODY-R1-S1" not in pkt and "BODY-R1-S1" not in minutes

    @pytest.mark.parametrize("verbatim_n", [0, 1, 2, 3, 10])
    def test_window_never_loses_or_duplicates_a_round(self, verbatim_n):
        session = make_session(4, verbatim_rounds=verbatim_n)
        older, verbatim = session.context_window()
        assert [r.number for r in older + verbatim] == [1, 2, 3, 4]
