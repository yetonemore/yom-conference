"""cr09 — the October restyle finish: bar clearance, failed-take card,
Keep/Drop curation and long-take reading.

Template-level on purpose: the fixes are presentation, and the contract they
must not break is the *form encoding* the routes already parse. A FAILED take
is built straight from the models (the mock provider never fails), rendered
through the same partial the htmx path swaps, and judged on what the browser
would receive. The web-level test at the bottom posts exactly what the new
controls submit and checks the engine's answer.
"""

from __future__ import annotations

import re
from pathlib import Path

import jinja2
import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.models import (
    CurationAction,
    Expert,
    Round,
    Session,
    SessionStatus,
    Take,
    TakeStatus,
)
from conference_engine.web.app import create_app

WEB = Path(__file__).resolve().parents[1] / "src" / "conference_engine" / "web"
STYLE = (WEB / "static" / "style.css").read_text(encoding="utf-8")
BASE = (WEB / "templates" / "base.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def env() -> jinja2.Environment:
    from conference_engine.web.gateway_front import join_prefix

    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(WEB / "templates")),
        autoescape=True,
    )
    # Standalone identity — same default create_app registers on the real env.
    environment.globals["prefix"] = ""
    environment.globals["p"] = lambda path: join_prefix("", path)
    # Slice B: the partial renders takes through the safe markdown filter;
    # mirror create_app's registration so the bare env compiles the same way.
    from conference_engine.markdown_render import render_markdown_safe
    environment.filters["render_md"] = render_markdown_safe
    return environment


def make_session(failed_seat: int | None = None, curated: bool = False,
                 long_take: bool = False, status: SessionStatus = SessionStatus.ACTIVE) -> Session:
    experts = [Expert(seat=i, alias=f"expert-{i}", model="mock/test") for i in (1, 2, 3)]
    takes = []
    for seat in (1, 2, 3):
        if seat == failed_seat:
            takes.append(Take(
                seat=seat, round_number=1,
                content=f"[ERROR] Expert {seat}: provider timeout after 120s",
                status=TakeStatus.FAILED,
            ))
        else:
            content = ("A long answer about the prompt. " * 120) if long_take \
                else f"Take from seat {seat}."
            takes.append(Take(seat=seat, round_number=1, content=content))
    rnd = Round(number=1, takes=takes)
    if curated:
        rnd.curation = CurationAction(round_number=1, keep_seats=[1], comment="go deeper")
        for t in takes:
            if t.status is not TakeStatus.FAILED:
                t.status = TakeStatus.EXCLUDED if t.seat == 2 else TakeStatus.KEPT
    return Session(prompt="test prompt", status=status, experts=experts,
                   rounds=[rnd], max_rounds=10)


def render(env: jinja2.Environment, session: Session, error=None) -> str:
    """Mirror routes._session_context — the one context shape the partial gets."""
    last = session.rounds[-1] if session.rounds else None
    return env.get_template("_session_body.html").render(
        session=session,
        current_round=last,
        needs_curation=last is not None and last.curation is None
        and session.status is SessionStatus.ACTIVE,
        error=error,
        artifacts=None,
    )


def inputs_named(html: str, name: str) -> list[str]:
    return re.findall(r"<input[^>]*\bname=\"" + name + r"\"[^>]*>", html)


class TestKeepDropCuration:
    def test_one_keepdrop_per_take_keep_is_default(self, env):
        html = render(env, make_session())
        drops = inputs_named(html, "exclude_seats")
        assert len(drops) == 3
        for tag in drops:
            assert 'class="keepdrop-input"' in tag
            assert "checked" not in tag, "Keep must be the default (nothing posted)"
            assert 'role="switch"' in tag
        assert html.count("✓ Keep") == 3 and html.count("✕ Drop") == 3

    def test_keepdrop_posts_the_existing_exclude_field(self, env):
        """Checked = Drop = exclude_seats=<seat>, the exact old encoding."""
        html = render(env, make_session())
        for seat in (1, 2, 3):
            assert re.search(
                r'<input[^>]*name="exclude_seats"[^>]*value="' + str(seat) + r'"', html
            ) or re.search(
                r'<input[^>]*value="' + str(seat) + r'"[^>]*name="exclude_seats"', html
            )

    def test_excuse_is_a_separate_small_action(self, env):
        html = render(env, make_session())
        excuses = inputs_named(html, "excuse_seats")
        assert len(excuses) == 3
        for tag in excuses:
            assert 'class="excuse-input"' in tag
            assert "checked" not in tag
        assert html.count("Excuse from session") == 3
        # the excuse control lives outside the Keep/Drop segment
        for block in re.findall(r'<div class="keepdrop">.*?</div>', html, re.S):
            assert "excuse_seats" not in block

    def test_read_full_checkbox_never_reaches_the_server(self, env):
        html = render(env, make_session(long_take=True))
        for tag in re.findall(r'<input[^>]*class="take-expand"[^>]*>', html):
            assert "name=" not in tag

    def test_round_comment_is_a_textarea(self, env):
        html = render(env, make_session())
        assert re.search(r'<textarea[^>]*name="comment"', html)
        assert not re.search(r'<input[^>]*name="comment"', html)

    def test_curate_form_keeps_its_native_fallback(self, env):
        html = render(env, make_session())
        curate_form = re.search(r"<form[^>]*curate[^>]*>", html).group(0)
        assert 'method="post"' in curate_form and "action=" in curate_form

    def test_promote_button_still_states_its_seat(self, env):
        html = render(env, make_session())
        assert 'hx-vals=\'{"promote_chair_seat": "1"}\'' in html


class TestFailedTake:
    def test_failed_take_is_a_distinct_error_card(self, env):
        html = render(env, make_session(failed_seat=2))
        assert "card-failed" in html
        assert "take-error" in html
        assert "[ERROR] Expert 2: provider timeout after 120s" in html
        assert "badge-failed" in html

    def test_failed_take_says_the_round_continued(self, env):
        html = render(env, make_session(failed_seat=2))
        assert "Round continued without this seat." in html

    def test_failed_take_controls_are_disabled(self, env):
        html = render(env, make_session(failed_seat=2))
        for tag in inputs_named(html, "exclude_seats") + inputs_named(html, "excuse_seats"):
            if 'value="2"' in tag:
                assert "disabled" in tag, f"failed seat's control is live: {tag}"
            else:
                assert "disabled" not in tag
        promote = re.search(r'<button[^>]*name="promote_chair_seat"[^>]*value="2"[^>]*>', html)
        assert promote and "disabled" in promote.group(0)

    def test_failed_take_is_not_a_drop(self, env):
        """FAILED is a provider error, not a supervisor exclusion — no dashed
        dropped border, and the curated view keeps the error card."""
        html = render(env, make_session(failed_seat=2, curated=True))
        failed_card = re.search(r'<div class="card take-card[^"]*card-failed[^"]*"', html)
        assert failed_card and "card-dropped" not in failed_card.group(0)
        assert "Round continued without this seat." in html
        assert "Round 1 — Curated" in html

    def test_healthy_takes_stay_curatable_next_to_a_failure(self, env):
        html = render(env, make_session(failed_seat=2))
        assert html.count("✓ Keep") == 3  # the failed card shows the control, disabled
        live = [t for t in inputs_named(html, "exclude_seats") if "disabled" not in t]
        assert len(live) == 2


class TestBarClearance:
    def test_spacer_precedes_the_bar(self, env):
        html = render(env, make_session())
        assert 'class="action-bar-spacer"' in html
        assert html.index("action-bar-spacer") < html.index('class="action-bar"')

    def test_spacer_only_where_a_bar_exists(self, env):
        html = render(env, make_session(status=SessionStatus.SETUP))
        assert "action-bar-spacer" not in html
        assert 'class="action-bar"' not in html

    def test_css_clears_the_bar_including_the_home_indicator(self):
        assert "scroll-padding-bottom" in STYLE
        assert ".action-bar-spacer" in STYLE
        assert STYLE.count("env(safe-area-inset-bottom)") >= 3
        assert "--bar-h" in STYLE


class TestReading:
    def test_no_nested_scroll_box(self):
        block = re.search(r"\.take-content\s*\{[^}]*\}", STYLE).group(0)
        assert "max-height" not in block
        assert "overflow-y" not in block
        assert "-webkit-line-clamp" in block

    def test_clamp_has_a_read_full_way_out(self, env):
        html = render(env, make_session(long_take=True))
        assert html.count("take-read-toggle") >= 3
        assert "Read full" in html and "Collapse" in html
        assert ":has(.take-expand:checked)" in STYLE

    def test_no_has_support_means_full_text_not_a_trap(self):
        assert "@supports not selector(:has(*))" in STYLE

    def test_card_header_is_sticky(self):
        block = re.search(r"\.take-card \.card-header\s*\{[^}]*\}", STYLE).group(0)
        assert "position: sticky" in block

    def test_tap_targets_use_the_kit_floor(self):
        for sel in (".keepdrop-opt", ".excuse-label", ".take-read-toggle"):
            block = re.search(re.escape(sel) + r"\s*\{[^}]*\}", STYLE).group(0)
            assert "min-height: var(--tap)" in block, sel


class TestKitV2Wiring:
    def test_tool_css_lives_in_its_layer(self):
        assert "@layer yom-tool {" in STYLE

    def test_boot_knows_the_tool_ships_classic_only(self):
        tag = re.search(r"<script[^>]*yom-ds/boot\.js[^>]*>", BASE).group(0)
        assert 'data-yom-theme-ids="classic"' in tag


@pytest.fixture
def app(tmp_path):
    panel = [Expert(seat=i, alias=f"expert-{i}", model="mock/test") for i in (1, 2, 3)]
    cfg = EngineConfig(
        panel=panel, provider_mode="mock", max_rounds=5, max_experts=5,
        typical_experts=3, sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"), resource_log_dir=str(tmp_path / "resources"),
    )
    return create_app(cfg, skip_auth=True)


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


class TestTheNewControlsPostWhatTheServerParses:
    async def _round(self, client):
        resp = await client.post("/sessions", data={
            "prompt": "cr09 form parity", "anonymity": "on",
            "selected_seats": ["1", "2", "3"],
        }, follow_redirects=False)
        url = resp.headers["location"]
        await client.post(f"{url}/round", follow_redirects=False)
        return url

    async def test_all_keep_posts_nothing_and_keeps_everything(self, client):
        url = await self._round(client)
        # three unchecked Keep/Drop switches submit no exclude_seats at all
        resp = await client.post(f"{url}/curate", headers={"HX-Request": "true"},
                                 data={"comment": "all keep"}, follow_redirects=False)
        assert resp.status_code == 200
        assert resp.text.count("badge-kept") == 3

    async def test_drop_and_excuse_post_the_old_fields(self, client):
        url = await self._round(client)
        # Drop seat 2 (checked switch), excuse seat 3 (checked chip)
        resp = await client.post(f"{url}/curate", headers={"HX-Request": "true"},
                                 data={"exclude_seats": ["2"], "excuse_seats": ["3"],
                                       "comment": "drop 2, excuse 3"},
                                 follow_redirects=False)
        assert resp.status_code == 200
        assert "badge-excluded" in resp.text
        assert "drop 2, excuse 3" in resp.text
        # excused seat is gone from the next round
        resp = await client.post(f"{url}/round", headers={"HX-Request": "true"},
                                 follow_redirects=False)
        assert resp.text.count('name="exclude_seats"') == 2
