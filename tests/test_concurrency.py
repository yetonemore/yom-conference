"""BL-015 / C1 — the session read-modify-write must not lose committed state.

`SessionStore.save` serializes the whole session and does INSERT OR REPLACE.
Before this fix the web path did load → mutate → save with no lock, so two
overlapping requests for one session both read the pre-mutation state and the
second save discarded the first one's round — after its expert calls had
already been paid for.

The tests drive real concurrent ASGI requests. Verified by disabling the lock
in `_locked_session` and re-running:

* `test_double_tap_burns_no_wasted_expert_calls` is the real race detector —
  lock off it reports "got 2 (rounds: [1, 1])", i.e. both requests called the
  full panel and one round's work was thrown away.
* The others still pass with the lock off and are **regression guards**, not
  proofs. Final round count is 1 either way (the loser overwrites with its own
  equivalent round), and the anonymity toggle has no `await` between load and
  save, so today it cannot interleave — it would the moment that handler grows
  an async call, which is exactly what the guard is there to catch.
"""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from conference_engine.config import EngineConfig
from conference_engine.models import Expert
from conference_engine.session_store import SessionLocks, SessionStore
from conference_engine.web.app import create_app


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


async def _new_session(client) -> str:
    resp = await client.post(
        "/sessions",
        data={"prompt": "Concurrency probe", "anonymity": "on"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return resp.headers["location"].rsplit("/", 1)[-1]


@pytest.fixture
def slow_experts(monkeypatch):
    """Widen the race window and count provider calls.

    Without a delay the two requests can serialize by luck; the sleep forces
    the second request to start while the first is still mid-round.
    """
    import conference_engine.round_manager as rm

    original = rm.call_experts
    calls = []

    async def counting_slow(**kwargs):
        calls.append(kwargs.get("round_number"))
        await asyncio.sleep(0.05)
        return await original(**kwargs)

    monkeypatch.setattr(rm, "call_experts", counting_slow)
    return calls


class TestDoubleTapNextRound:
    @pytest.mark.asyncio
    async def test_double_tap_next_round_loses_no_round(self, client, slow_experts):
        session_id = await _new_session(client)

        await asyncio.gather(
            client.post(f"/sessions/{session_id}/round", follow_redirects=False),
            client.post(f"/sessions/{session_id}/round", follow_redirects=False),
        )

        view = await client.get(f"/sessions/{session_id}")
        assert view.status_code == 200
        assert "Round 1" in view.text

    @pytest.mark.asyncio
    async def test_double_tap_burns_no_wasted_expert_calls(self, client, slow_experts):
        """The money assertion: the losing request must be refused, not run.

        Pre-fix both requests called the panel (two rounds billed) and only one
        round survived. Post-fix the second request waits, then the BL-016
        curation gate refuses it before any provider call.
        """
        session_id = await _new_session(client)

        responses = await asyncio.gather(
            client.post(f"/sessions/{session_id}/round", follow_redirects=False),
            client.post(f"/sessions/{session_id}/round", follow_redirects=False),
        )

        assert len(slow_experts) == 1, (
            f"Expected 1 round of provider calls, got {len(slow_experts)} "
            f"(rounds: {slow_experts}) — the losing request burned tokens"
        )

        codes = sorted(r.status_code for r in responses)
        assert codes == [303, 409], f"Expected one success + one 409, got {codes}"

    @pytest.mark.asyncio
    async def test_persisted_session_has_exactly_one_round(
        self, app, client, slow_experts
    ):
        session_id = await _new_session(client)

        await asyncio.gather(
            client.post(f"/sessions/{session_id}/round", follow_redirects=False),
            client.post(f"/sessions/{session_id}/round", follow_redirects=False),
        )

        persisted = app.state.store.load(session_id)
        assert len(persisted.rounds) == 1
        assert len(persisted.rounds[0].takes) == 3


class TestConcurrentCurate:
    @pytest.mark.asyncio
    async def test_concurrent_curate_keeps_first_comment(self, app, client, slow_experts):
        """Two curate submissions: one applies, the other is refused (M10)."""
        session_id = await _new_session(client)
        await client.post(f"/sessions/{session_id}/round", follow_redirects=False)

        responses = await asyncio.gather(
            client.post(
                f"/sessions/{session_id}/curate",
                data={"comment": "first"}, follow_redirects=False,
            ),
            client.post(
                f"/sessions/{session_id}/curate",
                data={"comment": "second"}, follow_redirects=False,
            ),
        )

        codes = sorted(r.status_code for r in responses)
        assert codes == [303, 409]

        persisted = app.state.store.load(session_id)
        assert persisted.rounds[0].curation is not None
        # Whichever won, exactly one comment survived — no interleaved overwrite.
        assert persisted.rounds[0].curation.comment in {"first", "second"}


class TestConcurrentAnonymityToggle:
    @pytest.mark.asyncio
    async def test_two_toggles_apply_in_sequence(self, app, client):
        """Two toggles from one state must net out to the original value.

        Regression guard, not a proof: this handler currently has no ``await``
        between load and save, so the two requests cannot interleave today.
        Add one async call there without the lock and this starts failing —
        "the toggle didn't work" is what a lost update looks like to a user.
        """
        session_id = await _new_session(client)
        before = app.state.store.load(session_id).anonymity

        await asyncio.gather(
            client.post(f"/sessions/{session_id}/anonymity", follow_redirects=False),
            client.post(f"/sessions/{session_id}/anonymity", follow_redirects=False),
        )

        after = app.state.store.load(session_id).anonymity
        assert after == before, "Two toggles must cancel; a lost update leaves it flipped"


class TestStorageHardening:
    def test_wal_is_active(self, tmp_path):
        store = SessionStore(str(tmp_path / "wal.db"))
        assert store.journal_mode == "wal"
        store.close()

    def test_busy_timeout_is_set(self, tmp_path):
        store = SessionStore(str(tmp_path / "busy.db"))
        timeout = store._conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert timeout == 5000
        store.close()


class TestSessionLocks:
    @pytest.mark.asyncio
    async def test_same_id_returns_same_lock(self):
        locks = SessionLocks()
        assert locks.get("abc") is locks.get("abc")

    @pytest.mark.asyncio
    async def test_different_ids_do_not_block_each_other(self):
        """Per-session locks, not one global lock — unrelated sessions run free."""
        locks = SessionLocks()
        async with locks.get("session-a"):
            # Would deadlock (and time out) if both ids shared one lock.
            await asyncio.wait_for(locks.get("session-b").acquire(), timeout=0.5)
            locks.get("session-b").release()

    @pytest.mark.asyncio
    async def test_second_waiter_blocks_until_release(self):
        locks = SessionLocks()
        order = []

        async def worker(name):
            async with locks.get("shared"):
                order.append(f"{name}-in")
                await asyncio.sleep(0.01)
                order.append(f"{name}-out")

        await asyncio.gather(worker("a"), worker("b"))
        # Never interleaved: each critical section closes before the next opens.
        assert order in (
            ["a-in", "a-out", "b-in", "b-out"],
            ["b-in", "b-out", "a-in", "a-out"],
        )
