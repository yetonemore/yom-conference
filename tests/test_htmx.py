"""BL-025 / M8 — the htmx partial-update path.

Read this before trusting a green run
-------------------------------------
The rest of the suite proves **nothing** about htmx: no other test sends the
``HX-Request`` header, so every existing web test exercises the plain
POST/redirect/GET path. That path still works, which is the point of the
fallback — but a green 206 was equally green before htmx was wired at all.

What these tests do prove, server-side:

* an HX request gets **200 + a bare fragment**, not a 303 and not a whole page
* a plain request still gets its **303**, so refresh-safety survives
* the fragment carries the state the swap depends on — the error banner, the
  minutes card, the toggled anonymity label
* a refused action answers **200 on the HX path**, because htmx does not swap
  non-2xx responses and a 409 there would show the user nothing at all

What they cannot prove, and what has **not** been checked another way: that the
*browser* swaps the fragment, that scroll position actually survives a curation
tap, or that htmx's serialization carries what these tests feed the routes
directly. Those are client-side behaviours no pytest can observe, and the
hands-on browser pass did not happen this session — so the headline benefit of
BL-025 ("the page stops jumping to the top") is **argued, not demonstrated**.
First item for whoever reviews this: open it on a phone-width browser and tap
Exclude.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.models import Expert
from conference_engine.web.app import create_app

HX = {"HX-Request": "true"}


def make_web_config(tmp_path):
    panel = [
        Expert(seat=1, alias="alpha-strategist", model="mock/test"),
        Expert(seat=2, alias="beta-contrarian", model="mock/test"),
        Expert(seat=3, alias="gamma-analyst", model="mock/test"),
    ]
    return EngineConfig(
        panel=panel,
        provider_mode="mock",
        max_rounds=5,
        max_experts=5,
        typical_experts=3,
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "minutes"),
        resource_log_dir=str(tmp_path / "resources"),
    )


@pytest.fixture
def app(tmp_path):
    return create_app(make_web_config(tmp_path), skip_auth=True)


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _new_session(client):
    resp = await client.post("/sessions", data={
        "prompt": "htmx path test",
        "anonymity": "on",
        "selected_seats": ["1", "2", "3"],
    }, follow_redirects=False)
    return resp.headers["location"]


def assert_is_fragment(resp):
    """A swappable fragment: the body div, and no page chrome around it."""
    assert resp.status_code == 200, f"htmx does not swap {resp.status_code}"
    assert 'id="session-body"' in resp.text
    assert "<!DOCTYPE" not in resp.text
    assert "<html" not in resp.text


class TestFragmentVsFullPage:
    """Same route, two shapes, decided only by the HX-Request header."""

    @pytest.mark.asyncio
    async def test_round_returns_fragment_to_htmx(self, client):
        url = await _new_session(client)
        resp = await client.post(f"{url}/round", headers=HX, follow_redirects=False)
        assert_is_fragment(resp)

    @pytest.mark.asyncio
    async def test_round_still_redirects_without_htmx(self, client):
        """The fallback. Break this and the app needs JavaScript to work."""
        url = await _new_session(client)
        resp = await client.post(f"{url}/round", follow_redirects=False)
        assert resp.status_code == 303

    @pytest.mark.asyncio
    async def test_curate_returns_fragment(self, client):
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        resp = await client.post(f"{url}/curate", headers=HX,
                                 data={"comment": "go deeper"},
                                 follow_redirects=False)
        assert_is_fragment(resp)
        assert "go deeper" in resp.text

    @pytest.mark.asyncio
    async def test_summarize_returns_fragment(self, client):
        url = await _new_session(client)
        resp = await client.post(f"{url}/summarize", headers=HX, follow_redirects=False)
        assert_is_fragment(resp)
        assert "Marked for summary" in resp.text

    @pytest.mark.asyncio
    async def test_anonymity_toggle_returns_updated_fragment(self, client):
        """The swap replaces the toggle, so the new state must be in the reply."""
        url = await _new_session(client)
        resp = await client.post(f"{url}/anonymity", headers=HX, follow_redirects=False)
        assert_is_fragment(resp)
        assert "Anonymity OFF" in resp.text

    @pytest.mark.asyncio
    async def test_page_load_is_never_a_fragment(self, client):
        """GET is a real navigation — it must still return the whole document."""
        url = await _new_session(client)
        resp = await client.get(url)
        assert "<!DOCTYPE" in resp.text
        assert 'id="session-body"' in resp.text


class TestArtifactsSurviveTheSwap:
    """`?steno=1` is a query param; an htmx swap has no navigation to carry it."""

    @pytest.mark.asyncio
    async def test_wrap_fragment_includes_minutes_card(self, client):
        url = await _new_session(client)
        resp = await client.post(f"{url}/wrap", headers=HX, follow_redirects=False)
        assert_is_fragment(resp)
        assert "Minutes written" in resp.text
        assert "-minutes.md" in resp.text

    @pytest.mark.asyncio
    async def test_steno_fragment_includes_minutes_card(self, client):
        url = await _new_session(client)
        await client.post(f"{url}/wrap", follow_redirects=False)
        resp = await client.post(f"{url}/steno", headers=HX, follow_redirects=False)
        assert_is_fragment(resp)
        assert "Minutes written" in resp.text


class TestRefusalsStayVisible:
    """BL-016's gates must not go silent behind the swap.

    htmx 1.x ignores non-2xx responses, so returning the 409 to an htmx caller
    would mean a double-tapped action produced no banner, no error and no
    change — indistinguishable from the tap not registering.
    """

    @pytest.mark.asyncio
    async def test_uncurated_second_round_shows_the_error_to_htmx(self, client):
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        resp = await client.post(f"{url}/round", headers=HX, follow_redirects=False)
        assert_is_fragment(resp)          # 200, or nothing would render
        assert "Curate round 1" in resp.text

    @pytest.mark.asyncio
    async def test_same_refusal_is_still_409_without_htmx(self, client):
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        resp = await client.post(f"{url}/round", follow_redirects=False)
        assert resp.status_code == 409

    @pytest.mark.asyncio
    async def test_double_curate_shows_the_error_to_htmx(self, client):
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        await client.post(f"{url}/curate", data={"comment": "first"},
                          follow_redirects=False)
        resp = await client.post(f"{url}/curate", headers=HX,
                                 data={"comment": "second"}, follow_redirects=False)
        assert_is_fragment(resp)
        assert "already curated" in resp.text.lower()


class TestWiringIsActuallyPresent:
    """M8 was 'htmx loaded, zero hx-* attributes'. Guard the regression."""

    @pytest.mark.asyncio
    async def test_session_page_has_hx_attributes(self, client):
        url = await _new_session(client)
        text = (await client.get(url)).text
        assert "hx-post" in text
        assert 'hx-target="#session-body"' in text
        assert 'hx-swap="outerHTML"' in text

    @pytest.mark.asyncio
    async def test_every_hx_form_keeps_its_native_fallback(self, client):
        """No-JS parity: an hx-post form must still have method+action."""
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        text = (await client.get(url)).text
        for form in text.split("<form")[1:]:
            head = form.split(">")[0]
            if "hx-post" in head:
                assert 'method="post"' in head, f"no fallback on: {head[:120]}"
                assert "action=" in head, f"no fallback on: {head[:120]}"

    @pytest.mark.asyncio
    async def test_promote_chair_button_states_its_seat_explicitly(self, client):
        """hx-vals, not the submitter value.

        Whether htmx forwards a submit button's name/value varies by version. A
        silent drop would make chair promotion a no-op with no error anywhere,
        so the seat is sent explicitly.
        """
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        text = (await client.get(url)).text
        assert 'hx-vals=\'{"promote_chair_seat": "1"}\'' in text

    @pytest.mark.asyncio
    async def test_promote_chair_still_works_through_the_post_body(self, client):
        """The server contract behind that button, exercised directly."""
        url = await _new_session(client)
        await client.post(f"{url}/round", follow_redirects=False)
        resp = await client.post(f"{url}/curate", headers=HX,
                                 data={"promote_chair_seat": "2"},
                                 follow_redirects=False)
        assert_is_fragment(resp)
        assert "Chair: Seat 2" in resp.text
