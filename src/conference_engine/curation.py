"""Curation logic — supervisor's per-round keep/exclude/comment/excuse/promote."""

from __future__ import annotations

from conference_engine.models import (
    CurationAction,
    Round,
    Session,
    TakeStatus,
)


def apply_curation(session: Session, action: CurationAction) -> Round:
    """Apply supervisor curation to the most recent round.

    Returns the curated round. Mutates session state:
    - Marks takes as kept/excluded
    - Excuses experts (deactivates them)
    - Promotes chair if specified
    """
    if not session.rounds:
        raise ValueError("No rounds to curate")

    current = session.rounds[-1]
    current.curation = action

    for take in current.takes:
        if take.status in (TakeStatus.FAILED, TakeStatus.PENDING):
            # BL-023: a provider error is not an opinion the supervisor can
            # keep. Leaving it to fall through to KEPT is how
            # "[ERROR] Expert 2: provider error" got broadcast to the panel.
            # PENDING is a seat that has not landed yet.
            continue
        if take.run_state in ("queued", "running"):
            continue
        if take.seat in action.exclude_seats:
            take.status = TakeStatus.EXCLUDED
        else:
            take.status = TakeStatus.KEPT

    # BL-024/M5: keep_seats was written by the web route and read nowhere, so
    # it could disagree with what actually happened (it ignored FAILED takes).
    # Rewrite it from the outcome — the persisted curation is an audit record
    # of what was kept, not an unverified request.
    action.keep_seats = [t.seat for t in current.kept_takes]

    for seat in action.excuse_seats:
        expert = session.get_expert_by_seat(seat)
        if expert:
            expert.active = False

    if action.promote_chair_seat is not None:
        _promote_chair(session, action.promote_chair_seat)

    return current


def _promote_chair(session: Session, seat: int) -> None:
    """Promote an expert to chair, demoting any previous chair."""
    for expert in session.experts:
        expert.is_chair = (expert.seat == seat)
    session.chair_seat = seat


def default_curation(round_number: int) -> CurationAction:
    """Default curation: keep all, no comment."""
    return CurationAction(round_number=round_number)
