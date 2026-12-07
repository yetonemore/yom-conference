"""Gateway control client. httpx only. Never calls a provider SDK.

The live Gateway is a separate HTTPS service. Tests pass an ``httpx.MockTransport``. This module
does not open a socket unless a caller constructs a client with a real HTTPS URL.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

import httpx

# One batched waiter. The Gateway allows 30 requests a minute per client and
# caps a wait at 50 seconds. Staying at one waiter keeps a round well under that.
RATE_LIMIT_PER_MIN = 30
WAIT_TIMEOUT_CAP_S = 50
BODY_CAP_BYTES = 65536
PACKET_TARGET_BYTES = 44000

# These fields name a phone conversation or a completion ping. A room dispatch
# must never send them. The guard below fails the process if one is added.
FORBIDDEN_DISPATCH_KEYS = ("conversation_id", "notify_kind", "notify_target")

TERMINAL_STATES = frozenset(
    {"completed", "failed", "interrupted", "partial", "stopped", "rejected", "offline"}
)

TRUNCATION_NOTE = (
    "[truncated: oldest compressed context removed to fit the Gateway body cap]"
)
_ROLLING_MARK = "=== ROLLING CONTEXT"

PACKET_TRIM_NOTE = "[truncated: context pack item trimmed to fit Gateway body cap]"
# A whole nonce-framed untrusted block: BEGIN fence, body, matching END fence.
_UNTRUSTED_BLOCK_RE = re.compile(
    r"(<<<UNTRUSTED_DATA_([0-9a-f]+):BEGIN>>>)\n(.*?)\n(<<<UNTRUSTED_DATA_\2:END>>>)",
    re.DOTALL,
)

# Seat tasks publish these so the caller does not thread them through LiteLLM.
gateway_client_var: ContextVar[Optional["GatewayClient"]] = ContextVar(
    "cc_gateway_client", default=None
)
cancel_event_var: ContextVar[Optional[asyncio.Event]] = ContextVar(
    "cc_cancel_event", default=None
)
progress_var: ContextVar[Optional[Callable[[str], Any]]] = ContextVar(
    "cc_progress", default=None
)


def friendly_error_message(exc: BaseException) -> str:
    """Slice B §5: a human-readable cause for a failed seat.

    Replaces only the exception-name portion of the failure line — the
    ``[ERROR] Expert N: provider error — …`` framing and the ``provider
    timeout`` wording stay exactly as the record and tests know them. An
    unrecognized exception keeps its class name: honest, never invented.
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)):
        return "Request timed out"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Gateway rejected the request (HTTP {exc.response.status_code})"
    if isinstance(exc, httpx.ConnectError):
        return "Could not reach provider (connection error)"
    return type(exc).__name__


class GatewayURLError(ValueError):
    """The Gateway URL is not HTTPS, and the host is not a test fake."""


@dataclass
class SurfaceOffer:
    machine_id: str
    machine_label: str
    surface_id: str
    label: str
    kind: str
    live: bool
    selectable: bool
    model_id: str = ""
    vendor: str = ""

    @property
    def key(self) -> str:
        return f"{self.machine_id}~{self.surface_id}"


@dataclass
class MachineListing:
    offers: list[SurfaceOffer]
    # True when the Gateway advertised room_capable on any surface.
    send_room: bool
    room_mode_advertised: bool


@dataclass
class GatewayOutcome:
    """One seat's terminal result. ``content`` is what may become the take."""

    ok: bool
    content: str
    supervisor_only: str = ""
    dispatch_id: str = ""
    stop_reason: str = ""
    elapsed_s: float = 0.0
    state: str = ""
    error_code: str = ""


def cleartext_allowed(url: str) -> bool:
    """HTTPS is always allowed. Cleartext only for a test-fake host."""
    parsed = urlparse(url)
    if parsed.scheme == "https":
        return True
    if parsed.scheme != "http":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host.endswith(".test") or host.endswith(".invalid")


def offers_from_machines(payload: dict) -> MachineListing:
    """Apply the shared room contract to a ``GET /control/v1/machines`` body.

    If any surface carries ``room_capable``, the Gateway supports room mode:
    offer only surfaces with ``room_capable: true`` and send ``room: true``.
    If no surface carries the key, offer only ids that start with ``room-``
    and do not send ``room``. Offline surfaces stay in the list, not selectable.
    """
    machines = payload.get("machines") if isinstance(payload, dict) else None
    if not isinstance(machines, list):
        machines = []
    flat: list[tuple[dict, dict, bool]] = []
    advertised = False
    for machine in machines:
        if not isinstance(machine, dict):
            continue
        connected = machine.get("connected", True)
        surfaces = machine.get("surfaces") or []
        if not isinstance(surfaces, list):
            continue
        for surface in surfaces:
            if not isinstance(surface, dict):
                continue
            if "room_capable" in surface:
                advertised = True
            flat.append((machine, surface, bool(connected)))

    offers: list[SurfaceOffer] = []
    for machine, surface, connected in flat:
        surface_id = str(surface.get("id") or "")
        if advertised:
            if surface.get("room_capable") is not True:
                continue
        elif not surface_id.startswith("room-"):
            continue
        live = bool(surface.get("live")) and connected
        offers.append(
            SurfaceOffer(
                machine_id=str(machine.get("machine_id") or ""),
                machine_label=str(machine.get("name") or machine.get("machine_id") or ""),
                surface_id=surface_id,
                label=str(surface.get("label") or surface_id),
                kind=str(surface.get("kind") or ""),
                live=live,
                selectable=live,
                model_id=str(surface.get("model_id") or surface.get("model") or ""),
                vendor=str(surface.get("vendor") or ""),
            )
        )
    return MachineListing(
        offers=offers, send_room=advertised, room_mode_advertised=advertised
    )


def _json_len(body: dict) -> int:
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _drop_oldest_compressed(text: str) -> str:
    """Remove the oldest round inside the rolling-context section, once."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(_ROLLING_MARK)), None)
    if start is None:
        return text
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("==="):
            end = j
            break
    body = lines[start + 1 : end]
    drop_at = next((k for k, line in enumerate(body) if line.startswith("Round ")), None)
    if drop_at is None:
        kept = lines[:start] + lines[end:]
        return "\n".join(kept)
    drop_end = drop_at + 1
    while drop_end < len(body) and not body[drop_end].startswith("Round "):
        drop_end += 1
    new_body = body[:drop_at] + body[drop_end:]
    return "\n".join(lines[: start + 1] + new_body + lines[end:])


def _trim_untrusted_bodies(text: str, ok: Callable[[str], bool]) -> str:
    """Trim INSIDE nonce fences, largest body first, keeping BEGIN/END paired.

    Each trimmed body ends with a visible note before its END fence, so no
    untrusted text is ever orphaned outside its frame. Already-minimized blocks
    are skipped and every iteration strictly reduces or minimizes one block,
    bounded to 64 steps so the event loop can never stall.
    """
    for _ in range(64):
        if ok(text):
            break
        matches = [
            m for m in _UNTRUSTED_BLOCK_RE.finditer(text)
            if m.group(3) != PACKET_TRIM_NOTE
        ]
        if not matches:
            break
        target = max(matches, key=lambda m: len(m.group(3).encode("utf-8")))
        body = target.group(3)
        body_bytes = len(body.encode("utf-8"))
        clean = (
            body.replace("\n" + PACKET_TRIM_NOTE, "")
            .replace(PACKET_TRIM_NOTE, "")
            .rstrip("\n")
        )
        over = len(text.encode("utf-8")) - PACKET_TARGET_BYTES
        if over > 0:
            budget = (
                len(clean.encode("utf-8")) - over
                - len(PACKET_TRIM_NOTE.encode("utf-8")) - 1
            )
            trimmed = clean.encode("utf-8")[: max(0, budget)].decode(
                "utf-8", errors="ignore"
            )
        else:
            trimmed = clean[: len(clean) // 2]
        new_body = (trimmed + "\n" + PACKET_TRIM_NOTE) if trimmed else PACKET_TRIM_NOTE
        if len(new_body.encode("utf-8")) >= body_bytes:
            half = clean[: len(clean) // 2]
            alt = (half + "\n" + PACKET_TRIM_NOTE) if half else PACKET_TRIM_NOTE
            if len(alt.encode("utf-8")) < body_bytes:
                new_body = alt
            else:
                new_body = PACKET_TRIM_NOTE
        if new_body == body:
            break
        text = text[: target.start(3)] + new_body + text[target.end(3):]
    return text


def _structural_fallback(text: str, ok: Callable[[str], bool]) -> str:
    """Last resort: keep headers, prompt slice, minimal fences, kept takes, instructions.

    Never front-slices across a fence: untrusted bodies stay framed (as a
    trim note) or the whole BEGIN/END block is dropped together. Uses rfind for
    the trailing instructions marker so a carried take cannot spoof it, and
    bounds oversized structural lines so the result always satisfies ``ok()``.
    """
    note = TRUNCATION_NOTE + "\n"
    matches = list(_UNTRUSTED_BLOCK_RE.finditer(text))
    if not matches:
        # No fences to orphan: keep the newest tail within budget.
        budget = max(1, PACKET_TARGET_BYTES - len(note.encode("utf-8")))
        candidate = note + text.encode("utf-8")[-budget:].decode("utf-8", errors="ignore")
        for _ in range(256):
            if ok(candidate) or len(candidate) <= len(note) + 40:
                break
            candidate = note + candidate[len(note) + 400:]
        return candidate

    head_lines = text[: matches[0].start()].splitlines()
    security_lines: list[str] = []
    other_structural: list[str] = []
    prose_lines: list[str] = []
    for line in head_lines:
        if line.startswith("SECURITY NOTICE"):
            security_lines.append(line)
        elif line.startswith(("===", "[VERBATIM", "[SECRETARY")):
            other_structural.append(line)
        else:
            prose_lines.append(line)
    prose = "\n".join(prose_lines).strip("\n")

    tail = text[matches[-1].end():]
    instr_at = tail.rfind("=== INSTRUCTIONS ===")
    if instr_at != -1:
        middle_tail = tail[:instr_at].strip("\n")
        instructions = tail[instr_at:]
    else:
        middle_tail = tail.strip("\n")
        instructions = ""

    def assemble(
        blocks: list[str],
        prose_text: str,
        mid_text: str,
        struct_lines: list[str],
        instr_text: str,
    ) -> str:
        parts = [note.rstrip("\n")] + struct_lines + security_lines
        if prose_text:
            parts.append(prose_text)
        parts.extend(blocks)
        if mid_text:
            parts.append(mid_text)
        if instr_text:
            parts.append(instr_text)
        return "\n".join(parts)

    blocks = [
        m.group(1) + "\n" + PACKET_TRIM_NOTE + "\n" + m.group(4)
        for m in matches
    ]
    struct_lines = list(other_structural)
    instr_text = instructions

    # Split remaining budget cleanly between prompt prose and post-pack sections
    # (supervisor comment + kept takes on Round 2+).
    fixed_bytes = len(assemble(blocks, "", "", struct_lines, instr_text).encode("utf-8"))
    avail = max(0, PACKET_TARGET_BYTES - fixed_bytes)
    prose_bytes = len(prose.encode("utf-8"))
    mid_bytes = len(middle_tail.encode("utf-8"))
    if prose_bytes + mid_bytes <= avail:
        prose_text = prose
        mid_text = middle_tail
    elif mid_bytes == 0:
        prose_text = prose.encode("utf-8")[:avail].decode("utf-8", errors="ignore")
        mid_text = ""
    elif prose_bytes == 0:
        prose_text = ""
        mid_text = middle_tail.encode("utf-8")[-avail:].decode("utf-8", errors="ignore")
    else:
        prose_budget = min(prose_bytes, max(avail // 2, avail - mid_bytes))
        mid_budget = max(0, avail - prose_budget)
        prose_text = prose.encode("utf-8")[:prose_budget].decode("utf-8", errors="ignore")
        mid_text = (
            middle_tail.encode("utf-8")[-mid_budget:].decode("utf-8", errors="ignore")
            if mid_budget > 0 else ""
        )

    candidate = assemble(blocks, prose_text, mid_text, struct_lines, instr_text)
    for _ in range(256):
        if ok(candidate):
            return candidate
        if len(mid_text) > 2000:
            mid_text = mid_text[2000:]
        elif len(prose_text) > 2000:
            prose_text = prose_text[:-2000]
        elif mid_text:
            mid_text = mid_text[max(1, len(mid_text) // 2):]
        elif prose_text:
            prose_text = prose_text[: len(prose_text) // 2]
        elif blocks:
            blocks = blocks[max(1, len(blocks) // 2):]
        elif len(struct_lines) > 1:
            # Drop excess non-security structural lines (e.g., >44 KB of === lines in prompt).
            struct_lines = struct_lines[: max(1, len(struct_lines) // 2)]
        elif struct_lines and len(struct_lines[0]) > 200:
            struct_lines = [struct_lines[0][: len(struct_lines[0]) // 2]]
        elif struct_lines:
            struct_lines = []
        elif len(instr_text) > 200:
            instr_text = instr_text[: len(instr_text) // 2]
        else:
            break
        candidate = assemble(blocks, prose_text, mid_text, struct_lines, instr_text)

    if not ok(candidate):
        # Drop any remaining untrusted blocks whole before hard byte clamp so
        # no nonce fence can ever be sliced mid-block.
        if blocks:
            candidate = assemble([], prose_text, mid_text, struct_lines, instr_text)
        if not ok(candidate):
            budget = max(1, PACKET_TARGET_BYTES - len(note.encode("utf-8")))
            candidate = note + candidate.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
            for _ in range(64):
                if ok(candidate) or len(candidate) <= len(note) + 40:
                    break
                candidate = note + candidate[len(note): max(len(note) + 40, len(candidate) - 400)]
    return candidate


def fit_instruction(instruction: str, make_body: Callable[[str], dict]) -> str:
    """Shrink a packet until the JSON body is within the Gateway cap.

    Order: drop the oldest compressed context, then trim inside untrusted
    fences, then a structural fallback. Anything removed leaves a visible
    note; nonce fences are never orphaned. The instruction stays at or under
    44000 bytes.
    """

    def ok(text: str) -> bool:
        if len(text.encode("utf-8")) > PACKET_TARGET_BYTES:
            return False
        return _json_len(make_body(text)) <= BODY_CAP_BYTES

    if ok(instruction):
        return instruction

    text = instruction
    changed = False
    while not ok(text):
        nxt = _drop_oldest_compressed(text)
        if nxt == text:
            break
        text = nxt
        changed = True

    if changed and TRUNCATION_NOTE not in text:
        text = TRUNCATION_NOTE + "\n" + text

    if ok(text):
        return text

    text = _trim_untrusted_bodies(text, ok)
    if ok(text):
        return text

    return _structural_fallback(text, ok)


def _new_dispatch_id() -> str:
    return uuid.uuid4().hex


def _error_code_of(item: dict) -> str:
    error = item.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or "")
    return str(item.get("error_code") or "")


class GatewayClient:
    """One Conference process's view of the control API."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        send_room: bool = False,
    ):
        if not cleartext_allowed(base_url):
            raise GatewayURLError(
                "Gateway URL must be HTTPS. Cleartext is only allowed for a "
                "test host ending in .test or .invalid."
            )
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.send_room = send_room
        self._transport = transport
        self._hits: list[float] = []

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def _acquire(self) -> None:
        """Block until this client is under 30 requests in the last minute."""
        while True:
            now = time.monotonic()
            self._hits = [stamp for stamp in self._hits if now - stamp < 60.0]
            if len(self._hits) < RATE_LIMIT_PER_MIN:
                self._hits.append(now)
                return
            wait = 60.0 - (now - self._hits[0]) + 0.05
            await asyncio.sleep(max(0.05, wait))

    def _dispatch_body(
        self,
        dispatch_id: str,
        machine_id: str,
        surface_id: str,
        instruction: str,
        *,
        send_room: bool,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "dispatch_id": dispatch_id,
            "machine_id": machine_id,
            "surface_id": surface_id,
            "instruction": instruction,
            "background": True,
        }
        if send_room:
            body["room"] = True
        present = [key for key in FORBIDDEN_DISPATCH_KEYS if key in body]
        if present:
            raise RuntimeError(f"refusing to send {present}")
        return body

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> httpx.Response:
        if json_body is not None:
            present = [key for key in FORBIDDEN_DISPATCH_KEYS if key in json_body]
            if present:
                raise RuntimeError(f"refusing to send {present}")
        await self._acquire()
        timeout = httpx.Timeout(70.0, read=70.0)
        async with httpx.AsyncClient(
            transport=self._transport,
            base_url=self.base_url,
            timeout=timeout,
        ) as http:
            response = await http.request(
                method,
                path,
                headers=self._headers(),
                json=json_body,
                params=params,
            )
        if response.status_code == 429:
            await asyncio.sleep(2.0)
            await self._acquire()
            async with httpx.AsyncClient(
                transport=self._transport,
                base_url=self.base_url,
                timeout=timeout,
            ) as http:
                response = await http.request(
                    method,
                    path,
                    headers=self._headers(),
                    json=json_body,
                    params=params,
                )
        return response

    async def list_machines(self) -> dict:
        response = await self._send("GET", "/control/v1/machines")
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {"machines": []}

    async def stop(self, dispatch_id: str) -> None:
        if not dispatch_id:
            return
        try:
            await self._send(
                "POST", f"/control/v1/dispatch/{dispatch_id}/stop", json_body={}
            )
        except Exception:
            return

    async def _dispatch_once(
        self, body: dict[str, Any]
    ) -> httpx.Response:
        return await self._send("POST", "/control/v1/dispatch", json_body=body)

    async def dispatch(
        self,
        machine_id: str,
        surface_id: str,
        instruction: str,
        *,
        send_room: Optional[bool] = None,
    ) -> tuple[str, dict]:
        """POST a background dispatch. A retry uses a new id. Returns (id, record)."""
        room = self.send_room if send_room is None else send_room

        def make_body(text: str, dispatch_id: str) -> dict[str, Any]:
            return self._dispatch_body(
                dispatch_id, machine_id, surface_id, text, send_room=room
            )

        # Fit against a stand-in id of the same length so the cap holds.
        fitted = fit_instruction(
            instruction, lambda text: make_body(text, "0" * 32)
        )
        last: Optional[httpx.Response] = None
        for _attempt in range(2):
            dispatch_id = _new_dispatch_id()
            body = make_body(fitted, dispatch_id)
            last = await self._dispatch_once(body)
            if last.status_code in (409, 503):
                continue
            last.raise_for_status()
            payload = last.json()
            if not isinstance(payload, dict):
                payload = {}
            return dispatch_id, payload
        assert last is not None
        last.raise_for_status()
        return "", {}

    async def wait(self, dispatch_ids: list[str], timeout_seconds: int) -> dict:
        seconds = int(timeout_seconds)
        if seconds < 0:
            seconds = 0
        if seconds > WAIT_TIMEOUT_CAP_S:
            seconds = WAIT_TIMEOUT_CAP_S
        response = await self._send(
            "POST",
            "/control/v1/dispatch/wait",
            json_body={"dispatch_ids": dispatch_ids, "timeout_seconds": seconds},
        )
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    async def result_text(self, dispatch_id: str) -> str:
        """Page the stored reply until ``next_offset`` is null."""
        parts: list[str] = []
        offset = 0
        for _page in range(64):
            response = await self._send(
                "GET",
                f"/control/v1/dispatch/{dispatch_id}/result",
                params={"offset": str(offset), "limit": "16384"},
            )
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, dict):
                break
            parts.append(str(page.get("text") or ""))
            nxt = page.get("next_offset")
            if nxt is None:
                break
            offset = int(nxt)
        return "".join(parts)

    async def _record(self, dispatch_id: str) -> dict:
        response = await self._send("GET", f"/control/v1/dispatch/{dispatch_id}")
        if response.status_code >= 400:
            return {}
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    async def ask(
        self,
        *,
        machine_id: str,
        surface_id: str,
        instruction: str,
        seat: int,
        timeout_s: Optional[float],
        cancel_event: Optional[asyncio.Event] = None,
        on_progress: Optional[Callable[[str], Any]] = None,
        send_room: Optional[bool] = None,
    ) -> GatewayOutcome:
        """Dispatch, long-poll, page the reply, and stop on cancel or deadline."""
        started = time.monotonic()
        deadline = None if timeout_s is None else started + float(timeout_s)
        dispatch_id = ""
        try:
            dispatch_id, record = await self.dispatch(
                machine_id, surface_id, instruction, send_room=send_room
            )
            state = str(record.get("state") or "")
            if state in TERMINAL_STATES:
                return await self._finish(
                    dispatch_id, record, seat, started, on_progress
                )
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    await self.stop(dispatch_id)
                    return self._failed(
                        seat, "cancelled", dispatch_id, started, state="stopped"
                    )
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    await self.stop(dispatch_id)
                    return self._failed(
                        seat,
                        f"provider timeout after {timeout_s}s",
                        dispatch_id,
                        started,
                        state="timeout",
                    )
                wait_for = WAIT_TIMEOUT_CAP_S if remaining is None else int(remaining)
                if wait_for > WAIT_TIMEOUT_CAP_S:
                    wait_for = WAIT_TIMEOUT_CAP_S
                if wait_for < 0:
                    wait_for = 0
                payload = await self._wait_interruptible(
                    dispatch_id, wait_for, cancel_event, deadline
                )
                if payload is None:
                    if cancel_event is not None and cancel_event.is_set():
                        await self.stop(dispatch_id)
                        return self._failed(
                            seat, "cancelled", dispatch_id, started, state="stopped"
                        )
                    await self.stop(dispatch_id)
                    return self._failed(
                        seat,
                        f"provider timeout after {timeout_s}s",
                        dispatch_id,
                        started,
                        state="timeout",
                    )
                item = _item_for(payload, dispatch_id)
                progress = ""
                if isinstance(item, dict):
                    progress = str(item.get("progress") or "")
                    if not progress:
                        result = item.get("result")
                        if isinstance(result, dict) and not item.get("ended"):
                            progress = str(result.get("excerpt") or "")
                if progress and on_progress is not None:
                    maybe = on_progress(progress)
                    if asyncio.iscoroutine(maybe):
                        await maybe
                state = str((item or {}).get("state") or "")
                ended = bool((item or {}).get("ended")) or state in TERMINAL_STATES
                if ended and isinstance(item, dict):
                    return await self._finish(
                        dispatch_id, item, seat, started, on_progress
                    )
        except asyncio.CancelledError:
            await self.stop(dispatch_id)
            raise
        except Exception as exc:
            await self.stop(dispatch_id)
            return self._failed(
                seat,
                f"provider error — {friendly_error_message(exc)}",
                dispatch_id,
                started,
                state="failed",
            )

    async def _wait_interruptible(
        self,
        dispatch_id: str,
        wait_for: int,
        cancel_event: Optional[asyncio.Event],
        deadline: Optional[float],
    ) -> Optional[dict]:
        wait_task = asyncio.create_task(self.wait([dispatch_id], wait_for))
        extras: list[asyncio.Task] = []
        if cancel_event is not None:
            extras.append(asyncio.create_task(cancel_event.wait()))
        timeout = None
        if deadline is not None:
            timeout = max(0.0, deadline - time.monotonic())
        try:
            done, _pending = await asyncio.wait(
                {wait_task, *extras},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            wait_task.cancel()
            for extra in extras:
                extra.cancel()
            raise
        if wait_task in done and not wait_task.cancelled():
            for extra in extras:
                extra.cancel()
            exc = wait_task.exception()
            if exc is not None:
                raise exc
            return wait_task.result()
        wait_task.cancel()
        for extra in extras:
            if extra not in done:
                extra.cancel()
        return None

    async def _finish(
        self,
        dispatch_id: str,
        item: dict,
        seat: int,
        started: float,
        on_progress: Optional[Callable[[str], Any]],
    ) -> GatewayOutcome:
        state = str(item.get("state") or "")
        error_code = _error_code_of(item)
        if not error_code or state == "":
            record = await self._record(dispatch_id)
            if not state:
                state = str(record.get("state") or "")
            if not error_code:
                error_code = _error_code_of(record)
            if not item.get("progress") and record.get("progress"):
                progress = str(record.get("progress") or "")
                if progress and on_progress is not None:
                    maybe = on_progress(progress)
                    if asyncio.iscoroutine(maybe):
                        await maybe
        elapsed = time.monotonic() - started
        if state == "completed":
            text = await self.result_text(dispatch_id)
            return GatewayOutcome(
                ok=True,
                content=text,
                dispatch_id=dispatch_id,
                stop_reason="completed",
                elapsed_s=elapsed,
                state=state,
            )
        if state in ("partial", "stopped", "interrupted"):
            text = await self.result_text(dispatch_id)
            label = "partial reply" if state == "partial" else state
            return GatewayOutcome(
                ok=False,
                content=f"[ERROR] Expert {seat}: {label}",
                supervisor_only=text,
                dispatch_id=dispatch_id,
                stop_reason=state,
                elapsed_s=elapsed,
                state=state,
                error_code=error_code,
            )
        if state == "rejected" and error_code == "busy":
            reason = "rejected (busy)"
        elif state in TERMINAL_STATES:
            reason = state
        else:
            reason = state or "failed"
        return self._failed(
            seat, reason, dispatch_id, started, state=state or "failed", error_code=error_code
        )

    def _failed(
        self,
        seat: int,
        reason: str,
        dispatch_id: str,
        started: float,
        *,
        state: str,
        error_code: str = "",
    ) -> GatewayOutcome:
        line = reason
        if not line.startswith("[ERROR]"):
            line = f"[ERROR] Expert {seat}: {reason}"
        return GatewayOutcome(
            ok=False,
            content=line,
            dispatch_id=dispatch_id,
            stop_reason=state,
            elapsed_s=time.monotonic() - started,
            state=state,
            error_code=error_code,
        )


def _item_for(payload: dict, dispatch_id: str) -> Optional[dict]:
    rows = payload.get("dispatches")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("dispatch_id") == dispatch_id:
            return row
    return None
