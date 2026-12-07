"""BL-024 / BL-026 — the low-severity batch from the GRK expert review.

Covers the items that were mechanically specified: keep_seats was a field that
lied (M5), non-atomic artifact writes, the deprecated utcnow call, the invalid
<a><button> markup, phone tap targets and safe-area insets.
"""

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conference_engine.curation import apply_curation, default_curation
from conference_engine.models import (
    CurationAction,
    Expert,
    Round,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.stenographer import Stenographer, artifact_stem

WEB_DIR = Path(__file__).resolve().parent.parent / "src" / "conference_engine" / "web"
STYLE_CSS = WEB_DIR / "static" / "style.css"
TEMPLATES = WEB_DIR / "templates"


def make_session(n_takes=3, **overrides):
    session = Session(
        prompt="Cleanup probe",
        experts=[Expert(seat=i + 1, alias=f"expert-{i + 1}", model="mock/test")
                 for i in range(n_takes)],
        status=SessionStatus.ACTIVE,
    )
    for k, v in overrides.items():
        setattr(session, k, v)
    session.rounds = [Round(number=1, takes=[
        Take(seat=i + 1, round_number=1, content=f"take {i + 1}")
        for i in range(n_takes)
    ])]
    return session


class TestKeepSeatsIsHonest:
    """M5: keep_seats was written by the route and read nowhere."""

    def test_keep_seats_records_what_was_actually_kept(self):
        session = make_session(3)
        apply_curation(session, CurationAction(round_number=1, exclude_seats=[2]))
        assert session.rounds[0].curation.keep_seats == [1, 3]

    def test_keep_seats_excludes_failed_takes(self):
        """The route's version counted a FAILED take as kept — it never was."""
        session = make_session(3)
        session.rounds[0].takes[1].status = TakeStatus.FAILED
        apply_curation(session, default_curation(1))
        assert session.rounds[0].curation.keep_seats == [1, 3]

    def test_stale_caller_supplied_keep_seats_is_corrected(self):
        session = make_session(2)
        action = CurationAction(round_number=1, keep_seats=[1, 2, 99],
                                exclude_seats=[1])
        apply_curation(session, action)
        assert action.keep_seats == [2], "A wrong request must not persist as fact"

    def test_keep_seats_survives_persistence(self, tmp_path):
        from conference_engine.session_store import SessionStore

        store = SessionStore(str(tmp_path / "k.db"))
        session = make_session(3)
        apply_curation(session, CurationAction(round_number=1, exclude_seats=[3]))
        store.save(session)
        loaded = store.load(session.id)
        assert loaded.rounds[0].curation.keep_seats == [1, 2]
        store.close()


class TestArtifactWritesAreAtomic:
    def test_no_temp_files_left_behind(self, tmp_path):
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
        steno.write(make_session())
        leftovers = list((tmp_path / "minutes").glob("*.tmp"))
        assert leftovers == []

    def test_all_four_artifacts_written(self, tmp_path):
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
        written = steno.write(make_session())
        assert set(written) == {"transcript", "minutes", "decisions", "attribution"}
        for path in written.values():
            assert path.exists() and path.read_text(encoding="utf-8").strip()

    def test_rewrite_replaces_cleanly(self, tmp_path):
        """A second write must not leave a truncated or doubled file."""
        steno = Stenographer(str(tmp_path / "minutes"), machine="local")
        session = make_session()
        first = steno.write(session)["transcript"].read_text(encoding="utf-8")
        session.rounds[0].takes[0].content = "revised take"
        second = steno.write(session)["transcript"].read_text(encoding="utf-8")
        assert "revised take" in second
        assert second.count("# Conference Transcript") == 1
        assert first != second


class TestNoDeprecatedUtcnow:
    def test_source_has_no_datetime_utcnow(self):
        """Deprecated in 3.12 and returns a naive datetime.

        Checks code lines only — a comment naming the deprecated call (to
        explain why it was replaced) is not a use of it.
        """
        src = Path(__file__).resolve().parent.parent / "src"
        offenders = []
        for path in src.rglob("*.py"):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if "datetime.utcnow()" in code:
                    offenders.append(f"{path.name}:{lineno}")
        assert offenders == []

    def test_stem_falls_back_to_aware_now_on_bad_timestamp(self):
        session = make_session()
        session.created_at = "not-a-timestamp"
        stem = artifact_stem(session, "local")
        stamp = stem.rsplit("_", 2)[-2:]
        parsed = datetime.strptime("_".join(stamp), "%Y-%m-%d_%H%M")
        delta = abs((datetime.now(timezone.utc).replace(tzinfo=None) - parsed).total_seconds())
        assert delta < 120


@pytest.fixture(scope="module")
def css() -> str:
    return STYLE_CSS.read_text(encoding="utf-8")


class TestPhoneMarkupAndTapTargets:
    def test_no_button_nested_in_anchor(self):
        """Invalid HTML; mobile browsers disagree about what it does."""
        pattern = re.compile(r"<a\b[^>]*>\s*(?:\{#.*?#\}\s*)?<button", re.DOTALL)
        for template in TEMPLATES.glob("*.html"):
            text = template.read_text(encoding="utf-8")
            assert not pattern.search(text), f"{template.name} nests <button> in <a>"

    def test_toggle_has_an_expanded_hit_area(self, css):
        """The pill is 28px tall — under the 48px minimum on its own."""
        assert ".toggle::before" in css

    def test_safe_area_insets_used(self, css):
        assert "env(safe-area-inset-bottom)" in css
        assert "env(safe-area-inset-left)" in css

    def test_viewport_fit_cover_present(self):
        """env() resolves to 0 without it."""
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        assert "viewport-fit=cover" in base

    def test_btn_link_class_defined(self, css):
        assert ".btn-link" in css


class TestMinutesDoNotMisreportFailures:
    """BL-023 follow-on: a provider timeout is not a supervisor exclusion.

    Introduced with TakeStatus.FAILED — `excluded = len(takes) - kept` swept
    failures into the excluded count, so the durable minutes claimed the
    supervisor had rejected a take nobody ever wrote.
    """

    def _session_with_failure(self):
        session = make_session(3, verbatim_rounds=0)
        session.rounds[0].takes[2].status = TakeStatus.FAILED
        session.rounds[0].takes[1].status = TakeStatus.EXCLUDED
        session.rounds[0].curation = CurationAction(round_number=1, exclude_seats=[2])
        return session

    def test_failed_take_not_counted_as_excluded(self):
        from conference_engine.stenographer import build_minutes

        out = build_minutes(self._session_with_failure())
        assert "1 kept, 1 excluded" in out

    def test_failure_is_reported_separately(self):
        from conference_engine.stenographer import build_minutes

        out = build_minutes(self._session_with_failure())
        assert "1 failed (provider error/timeout)" in out

    def test_clean_round_reports_no_failure_line(self):
        from conference_engine.stenographer import build_minutes

        session = make_session(2, verbatim_rounds=0)
        session.rounds[0].curation = default_curation(1)
        out = build_minutes(session)
        assert "failed" not in out
