"""One browser check: two fake gateway seats, cancel one, then curate.

Headless Chromium from this venv. The Gateway is an httpx mock on a .test host.
Nothing here dials a live gateway.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.request

import httpx
import pytest
import uvicorn

pytest.importorskip(
    "playwright.sync_api",
    reason="optional browser check; pip install '.[dev]' and install Chromium to run it",
)
from playwright.sync_api import sync_playwright

from conference_engine.config import EngineConfig
from conference_engine.gateway import GatewayClient
from conference_engine.web.app import create_app

_MACHINES = {
    "machines": [{
        "machine_id": "hub",
        "name": "Studio",
        "connected": True,
        "surfaces": [
            {"id": "room-fast", "label": "Fast", "kind": "grok", "live": True},
            {"id": "room-slow", "label": "Slow", "kind": "claude", "live": True},
        ],
    }]
}


class _Rooms:
    """room-fast completes on dispatch. room-slow stays up until stop."""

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
            surface = body.get("surface_id", "")
            self.ids[dispatch_id] = surface
            state = "completed" if surface == "room-fast" else "running"
            return httpx.Response(200, json={"dispatch_id": dispatch_id, "state": state})
        if path.endswith("/wait"):
            rows = []
            for dispatch_id in body.get("dispatch_ids", []):
                if dispatch_id not in self.stopped:
                    await self._event(dispatch_id).wait()
                rows.append({
                    "dispatch_id": dispatch_id,
                    "ended": True,
                    "state": "stopped",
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


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _wait_until_up(port: int) -> None:
    url = f"http://127.0.0.1:{port}/health"
    last = None
    for _ in range(50):
        try:
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last = exc
            time.sleep(0.1)
    raise RuntimeError(f"server did not start: {last}")


def _require_chromium() -> None:
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            browser.close()
    except Exception as exc:
        pytest.skip(f"Chromium is not installed for this Playwright: {exc}")


def test_playwright_two_fake_gateway_seats_cancel_one_then_curate(tmp_path):
    _require_chromium()
    rooms = _Rooms()
    client = GatewayClient(
        "http://fake-gateway.test",
        "tok",
        transport=httpx.MockTransport(rooms.handler),
    )
    config = EngineConfig(
        provider_mode="live",
        gateway_opt_in=True,
        panel=[],
        sessions_dir=str(tmp_path / "sessions"),
        artifacts_dir=str(tmp_path / "art"),
        resource_log_dir=str(tmp_path / "res"),
        auth_token="not-used",
    )
    app = create_app(config, skip_auth=True)
    app.state.machines_payload = _MACHINES
    app.state.gateway = client
    app.state.supervisor.gateway = client

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        _wait_until_up(port)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/sessions/new")
            page.fill("#prompt", "two gateway seats")
            page.locator('input[name="gateway_pick"][value="hub~room-fast"]').check()
            page.locator('input[name="gateway_pick"][value="hub~room-slow"]').check()
            page.get_by_role("button", name="Start Conference").click()
            page.get_by_role("button", name="Next Round").click()
            page.locator("#seat-state-1").wait_for(timeout=15000)
            page.locator("#seat-state-2").wait_for(timeout=15000)
            assert page.locator("#seat-state-1 .seat-state").inner_text().strip()
            assert page.locator("#seat-state-2 .seat-state").inner_text().strip()
            page.locator("#seat-state-2").get_by_role("button", name="Cancel seat").click()
            page.get_by_role("heading", name="Curate").wait_for(timeout=15000)
            assert "fast answer" in page.content()
            page.get_by_role("button", name="Apply Curation").click()
            page.get_by_role("heading", name="Curated").wait_for(timeout=15000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
