"""Background rounds: save as seats land, recover on restart, cancel one seat."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from conference_engine.config import EngineConfig
from conference_engine.gateway import GatewayClient
from conference_engine.models import Expert, Session, SessionStatus, Take, TakeStatus
from conference_engine.round_manager import RoundManager
from conference_engine.round_runner import RoundSupervisor, recover_on_startup
from conference_engine.session_store import SessionLocks, SessionStore


class _Gateway:
    """Fast seat completes on dispatch. Slow seat holds the long-poll until stop.

    The wait is parked on an Event created inside the handler, on the same
    loop as the client. A tight loop of immediate waits would burn the 30/min
    budget and sleep for a minute.
    """

    def __init__(self):
        self.stopped: list[str] = []
        self.ids: dict[str, str] = {}
        self._events: dict[str, asyncio.Event] = {}

    def _event(self, dispatch_id: str) -> asyncio.Event:
        event = self._events.get(dispatch_id)
        if event is None:
            event = asyncio.Event()
            self._events[dispatch_id] = event
        if dispatch_id in self.stopped:
            event.set()
        return event

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}") if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/control/v1/dispatch":
            dispatch_id = body["dispatch_id"]
            surface = body["surface_id"]
            self.ids[dispatch_id] = surface
            if surface == "room-fast":
                return httpx.Response(200, json={"dispatch_id": dispatch_id, "state": "completed"})
            return httpx.Response(200, json={"dispatch_id": dispatch_id, "state": "running"})
        if path.endswith("/wait"):
            rows = []
            for dispatch_id in body.get("dispatch_ids", []):
                if dispatch_id not in self.stopped:
                    await self._event(dispatch_id).wait()
                stopped = dispatch_id in self.stopped
                rows.append({
                    "dispatch_id": dispatch_id,
                    "ended": stopped,
                    "state": "stopped" if stopped else "running",
                    "progress": "still going",
                })
            return httpx.Response(200, json={"dispatches": rows})
        if path.endswith("/stop"):
            dispatch_id = path.split("/")[-2]
            self.stopped.append(dispatch_id)
            self._event(dispatch_id).set()
            return httpx.Response(200, json={"ok": True})
        if path.endswith("/result"):
            return httpx.Response(200, json={"text": "fast answer", "next_offset": None})
        if request.method == "GET":
            dispatch_id = path.rstrip("/").split("/")[-1]
            surface = self.ids.get(dispatch_id, "")
            if dispatch_id in self.stopped:
                state = "stopped"
            elif surface == "room-fast":
                state = "completed"
            else:
                state = "running"
            return httpx.Response(200, json={"state": state, "dispatch_id": dispatch_id})
        return httpx.Response(404, json={})


def _stack(tmp_path, fake: _Gateway):
    locks = SessionLocks()
    store = SessionStore(str(tmp_path / "s.db"), locks=locks)
    config = EngineConfig(
        provider_mode="live",
        expert_timeout_s=120,
        sessions_dir=str(tmp_path / "sessions"),
        anonymity_default=True,
    )
    manager = RoundManager(config, store, locks=locks)
    client = GatewayClient(
        "http://fake-gateway.test", "tok", transport=httpx.MockTransport(fake.handler)
    )
    supervisor = RoundSupervisor(manager, store, locks, gateway=client)
    return store, manager, supervisor


def _experts():
    return [
        Expert(seat=1, alias="Fast", model="", kind="gateway", options={
            "machine_id": "hub", "surface_id": "room-fast", "timeout_s": 30, "send_room": False,
        }),
        Expert(seat=2, alias="Slow", model="", kind="gateway", options={
            "machine_id": "hub", "surface_id": "room-slow", "timeout_s": 30, "send_room": False,
        }),
    ]


@pytest.mark.asyncio
async def test_fast_seat_is_saved_before_the_slow_one_returns(tmp_path):
    fake = _Gateway()
    store, manager, supervisor = _stack(tmp_path, fake)
    session = Session(prompt="race", status=SessionStatus.ACTIVE, experts=_experts(), anonymity=True)
    store.save(session)
    loaded = store.load(session.id)
    rnd = manager.arm_round(loaded)
    task = asyncio.create_task(supervisor._run(session.id, rnd.number))
    fast = None
    slow = None
    for _ in range(80):
        current = store.load(session.id)
        takes = {t.seat: t for t in current.rounds[-1].takes}
        fast, slow = takes[1], takes[2]
        if fast.status == TakeStatus.KEPT and slow.run_state == "running":
            break
        await asyncio.sleep(0.05)
    else:
        task.cancel()
        raise AssertionError(f"fast={fast.status if fast else None} slow={slow.run_state if slow else None}")
    # Anonymity is on, and the seat's own name is the word in the answer.
    assert fast.content == "Expert 1 answer"
    assert fast.supervisor_only == "fast answer"
    assert fast.identity_redacted
    assert slow.status == TakeStatus.PENDING
    supervisor.cancel_seat(session.id, rnd.number, 2)
    await asyncio.wait_for(task, timeout=5)
    done = store.load(session.id)
    assert {t.seat: t.run_state for t in done.rounds[-1].takes}[2] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_one_seat_leaves_the_other_running(tmp_path):
    fake = _Gateway()
    # Both seats wait until stop, so neither finishes on its own.
    fake.ids = {}

    async def both_slow(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}") if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/control/v1/dispatch":
            dispatch_id = body["dispatch_id"]
            fake.ids[dispatch_id] = body["surface_id"]
            return httpx.Response(200, json={"dispatch_id": dispatch_id, "state": "running"})
        return await fake.handler(request)

    store, manager, supervisor = _stack(tmp_path, fake)
    # Replace the transport by rebuilding the client on the same fake, with both slow.
    supervisor.gateway = GatewayClient(
        "http://fake-gateway.test", "tok", transport=httpx.MockTransport(both_slow)
    )
    session = Session(
        prompt="cancel one", status=SessionStatus.ACTIVE, experts=_experts(), anonymity=True,
    )
    store.save(session)
    rnd = manager.arm_round(store.load(session.id))
    task = asyncio.create_task(supervisor._run(session.id, rnd.number))
    for _ in range(80):
        current = store.load(session.id)
        states = {t.seat: t.run_state for t in current.rounds[-1].takes}
        if states.get(1) == "running" and states.get(2) == "running":
            break
        await asyncio.sleep(0.05)
    else:
        task.cancel()
        raise AssertionError("seats never reached running")
    supervisor.cancel_seat(session.id, rnd.number, 1)
    cancelled = None
    for _ in range(80):
        current = store.load(session.id)
        takes = {t.seat: t for t in current.rounds[-1].takes}
        cancelled = takes[1]
        other = takes[2]
        if cancelled.run_state == "cancelled" and other.run_state == "running":
            break
        await asyncio.sleep(0.05)
    else:
        task.cancel()
        raise AssertionError("cancel did not leave the other seat running")
    assert "cancelled" in cancelled.content
    assert other.run_state == "running"
    supervisor.cancel_round(session.id, rnd.number)
    await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_restart_marks_running_seats_failed_and_stops_dispatch(tmp_path):
    locks = SessionLocks()
    store = SessionStore(str(tmp_path / "restart.db"), locks=locks)
    stopped: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stop"):
            stopped.append(request.url.path.split("/")[-2])
        return httpx.Response(200, json={"ok": True})

    client = GatewayClient(
        "http://fake-gateway.test", "tok", transport=httpx.MockTransport(handler)
    )
    session = Session(
        prompt="restart", status=SessionStatus.ACTIVE,
        experts=[Expert(seat=1, alias="A", model="m")],
    )
    session.rounds = [type(session).rounds.__class__() if False else __import__(
        "conference_engine.models", fromlist=["Round"]
    ).Round(number=1, takes=[
        Take(
            seat=1, round_number=1, content="", status=TakeStatus.PENDING,
            run_state="running", dispatch_id="dispatch-restart",
        ),
        Take(seat=2, round_number=1, content="already done", status=TakeStatus.KEPT, run_state=""),
    ])]
    store.save(session)
    count = await recover_on_startup(store, client)
    assert count == 1
    loaded = store.load(session.id)
    failed = loaded.rounds[-1].takes[0]
    assert failed.status == TakeStatus.FAILED
    assert failed.run_state == "failed"
    assert "interrupted by restart" in failed.content
    assert loaded.rounds[-1].takes[1].status == TakeStatus.KEPT
    assert stopped == ["dispatch-restart"]
