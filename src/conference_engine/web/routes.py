"""Web routes — all D18 conference controls, phone-first.

Stages: S0 setup → S2 round takes → S3 curation → S4 broadcast → S5 chair → S6 summary → S7 wrap.

BL-025/M8 — two response shapes, one context
--------------------------------------------
Every mutating route ends in :func:`_render_session`, which branches on the
``HX-Request`` header:

* **htmx** → 200 + the ``_session_body.html`` fragment, swapped in place. The
  phone keeps its scroll position instead of being thrown back to the top of
  the page after every curation tap.
* **plain browser** → the 303 redirect it has always sent (POST/redirect/GET,
  so a refresh does not re-post). Nothing here requires JavaScript; if htmx
  fails to load, the forms still work.

The context for both is built in exactly one place, :func:`_session_context`.
Building it twice is how the fragment quietly loses a variable and renders a
blank section.
"""

from __future__ import annotations

import asyncio
import copy
import re
from contextlib import asynccontextmanager
from pathlib import PurePosixPath

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import yaml

from conference_engine.context_pack import (
    extract_deterministic_minutes,
    render_round_minutes,
    sanitize_header_field,
    validate_never_send_patterns,
)
from conference_engine.dispatcher_hook import prepare_prompt
from conference_engine.gateway import offers_from_machines
from conference_engine.identity import names_for_seat
from conference_engine.models import (
    ContextItem,
    ContextItemKind,
    ContextMode,
    ContextPack,
    CurationAction,
    Expert,
    NeverSendPolicy,
    PacketFormat,
    SessionStatus,
    Take,
    TakeStatus,
    _utcnow,
)
from conference_engine.packet_builder import (
    build_chair_packet,
    build_packet_for_seat,
    exposure_tags_for_seat,
)
from conference_engine.participants import (
    PrepareError,
    apply_anonymity,
    participant_for,
    quarantine_raw_event_stream,
)
from conference_engine.round_manager import (
    LifecycleError,
    PanelCapExceeded,
    RoundCapReached,
    UnknownSeat,
)
from conference_engine.round_runner import (
    chair_provider_running,
    chair_synthesis_in_progress,
    provider_round_running,
    round_in_progress,
)
from conference_engine.stenographer import artifact_stem, build_chair_synthesis
from conference_engine.templates_store import (
    MAX_PANEL_YAML_BYTES,
    MAX_TEMPLATE_IMPORT_BYTES,
    TemplateError,
    export_bundle_json,
    export_bundle_yaml,
    export_template_json,
    export_template_yaml,
    parse_templates_payload,
    safe_load_no_alias,
    seed_starter_templates,
    validate_template_dict,
)
from conference_engine.web.gateway_front import path_with_prefix

router = APIRouter()

# Slice A: the manual Context Pack intake. Uploads are text-only and capped so
# a phone form cannot wedge the store with a binary blob.
MAX_PACK_UPLOAD_BYTES = 512 * 1024
_PACK_ITEM_KINDS = {"verbatim_paste", "summary"}
_PACK_ITEM_TAGS = {"public", "trusted", "confidential", "local_only"}
_PICKER_KEY_RE = re.compile(
    r"^(?:panel~\d{1,4}|(?!panel~)[A-Za-z0-9._-]{1,64}~[A-Za-z0-9._:-]{1,64})$"
)
_MODE_BADGES = {
    "0": "Mode 0 · Blind",
    "1": "Mode 1 · Pack",
    "1.5": "Mode 1.5 · Lookup",
    "2a": "Mode 2a · Live read",
    "2b": "Mode 2b · Live write",
}


def _templates(request: Request):
    return request.app.state.templates


def _manager(request: Request):
    return request.app.state.manager


def _store(request: Request):
    return request.app.state.store


def _config(request: Request):
    return request.app.state.config


def _seat_number(raw: str, field_name: str) -> int:
    """Parse one form seat. A non-numeric value is a form error, not a crash."""
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"{field_name} must be a whole number, not {raw!r}."
        ) from None


def _optional_seat(raw: str, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    return _seat_number(raw, field_name)


def _seat_list(values: list[str], field_name: str) -> list[int]:
    seats: list[int] = []
    for raw in values:
        if raw is None or raw == "":
            continue
        seats.append(_seat_number(raw, field_name))
    return seats


async def _pack_from_form(form) -> ContextPack | None:
    """Build the manual Context Pack from the new-session form, or None.

    Raises ValueError with a form-safe message on bad kind/tag, an oversized
    upload, or a file that is not UTF-8 text (NUL byte or decode failure).
    """
    paste = str(form.get("pack_item_content") or "")
    if len(paste.encode("utf-8")) > MAX_PACK_UPLOAD_BYTES:
        raise ValueError(
            f"Context Pack paste is too large (max {MAX_PACK_UPLOAD_BYTES // 1024} KB)."
        )
    upload = form.get("pack_file")
    file_text: str | None = None
    file_name = ""
    if upload is not None and getattr(upload, "filename", ""):
        # Bounded read: never buffer more than the cap + 1 byte (A-07).
        raw = await upload.read(MAX_PACK_UPLOAD_BYTES + 1)
        if len(raw) > MAX_PACK_UPLOAD_BYTES:
            raise ValueError(
                f"Context Pack file is too large (max {MAX_PACK_UPLOAD_BYTES // 1024} KB)."
            )
        if b"\x00" in raw:
            raise ValueError("Context Pack file must be UTF-8 text, not binary.")
        try:
            file_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Context Pack file must be UTF-8 text, not binary.") from None
        # Basename only, then strip header/frame delimiters (A-05): a filename
        # is operator-supplied metadata rendered outside the untrusted fences.
        file_name = sanitize_header_field(
            PurePosixPath(str(upload.filename).replace("\\", "/")).name
        )

    if not paste.strip() and not (file_text or "").strip():
        return None

    kind_raw = str(form.get("pack_item_kind") or "verbatim_paste")
    if kind_raw not in _PACK_ITEM_KINDS:
        raise ValueError(f"Unknown pack item kind {kind_raw!r}.")
    tag = str(form.get("pack_item_tag") or "public").strip().lower()
    if tag not in _PACK_ITEM_TAGS:
        raise ValueError(f"Unknown egress tag {tag!r}.")
    label = sanitize_header_field(str(form.get("pack_item_label") or ""))
    # Hidden "off" + checkbox "on": unchecked means explicitly off; a form
    # that sends neither (old clients) defaults to the safe untrusted=True.
    flags = form.getlist("pack_item_untrusted")
    untrusted = ("on" in flags) if flags else True

    items: list[ContextItem] = []
    if paste.strip():
        items.append(ContextItem(
            kind=ContextItemKind(kind_raw),
            label=label or "Pasted item",
            content=paste,
            source_ref="manual paste",
            untrusted=untrusted,
            egress_tags=[tag],
        ))
    if file_text is not None and file_text.strip():
        items.append(ContextItem(
            kind=ContextItemKind.VERBATIM_FILE,
            label=label or file_name,
            content=file_text,
            source_ref=file_name,
            untrusted=untrusted,
            egress_tags=[tag],
        ))
    return ContextPack(
        title=sanitize_header_field(str(form.get("pack_title") or "")),
        items=items,
    )


def _guards_from_form(form) -> tuple[NeverSendPolicy, list[str]]:
    """Never Send rules (one per line) and Never Redact phrases (comma/newline).

    Invalid rules raise ValueError before any session is created.
    """
    patterns = [
        line.strip()
        for line in str(form.get("never_send_patterns") or "").splitlines()
        if line.strip()
    ]
    validate_never_send_patterns(patterns)
    never_redact = [
        phrase.strip()
        for phrase in re.split(r"[,\n]", str(form.get("never_redact") or ""))
        if phrase.strip()
    ]
    return NeverSendPolicy(blocked_patterns=patterns), never_redact


@asynccontextmanager
async def _locked_session(request: Request, session_id: str):
    """Hold the per-session lock across the whole load → mutate → save cycle.

    BL-015: the lock is acquired *before* the load. Two overlapping requests
    for one session would otherwise both read the pre-mutation state and the
    second save would discard the first one's round — after its expert calls
    were already paid for. Yields ``None`` when the session does not exist.
    """
    async with request.app.state.locks.hold(session_id):
        yield _store(request).load(session_id)


@router.get("/health")
async def health(request: Request):
    """JSON status. ``example_config`` is true when config.yaml was missing.

    There was no status document before this. The boolean lives here so the
    CLI warning is also visible to a probe, and no template is involved.
    """
    cfg = _config(request)
    return {
        "ok": True,
        "example_config": bool(getattr(cfg, "loaded_example_config", False)),
    }


# --- S0: Home / session list ---

@router.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """List sessions + new-session button, with honest first-run guidance."""
    store = _store(request)
    config = _config(request)
    session_ids = store.list_sessions()
    sessions = []
    for sid in session_ids[:20]:
        s = store.load(sid)
        if s:
            sessions.append(s)
    blocked = _example_blocks_live(config)
    online_offers = None
    if not blocked and getattr(config, "gateway_opt_in", False):
        listing = await _gateway_listing(request)
        online_offers = (
            sum(1 for o in listing.offers if o.live) if listing is not None else 0
        )
    return _templates(request).TemplateResponse(request, "index.html", context={
        "sessions": sessions,
        "example_blocked": blocked,
        "provider_mode": config.provider_mode,
        "online_offers": online_offers,
        "has_templates": bool(store.list_templates()),
    })


# --- S0: New session form ---

@router.get("/sessions/new", response_class=HTMLResponse)
async def new_session_form(request: Request, template: str = ""):
    """Show prompt intake + participant/chair select.

    Slice B: ``?template=<id>`` pre-fills the form server-side, so the chips
    work with JavaScript off. An unknown id shows the plain form with a banner.
    """
    context = await _new_session_context(request)
    if template:
        tpl = _store(request).load_template(template)
        if tpl is None:
            context["error"] = f"Template {template!r} was not found."
        else:
            context["template"] = tpl
    return _templates(request).TemplateResponse(request, "new_session.html", context=context)


@router.post("/sessions", response_class=HTMLResponse)
async def create_session(
    request: Request,
    prompt: str = Form(...),
    anonymity: str = Form("on"),
    label_format: str = Form(""),
    chair_seat: str = Form(""),
    selected_seats: list[str] = Form([]),
    gateway_pick: list[str] = Form([]),
):
    """Create session from form. D16 hook stub runs on prompt."""
    manager = _manager(request)
    config = _config(request)
    view = await _new_session_context(request)

    if _example_blocks_live(config):
        view["error"] = (
            "This process loaded the example config. Copy config.example.yaml "
            "to config.yaml before a live session. No example panel is offered."
        )
        return _templates(request).TemplateResponse(
            request, "new_session.html", context=view, status_code=400
        )

    prep = await prepare_prompt(prompt)
    clean_prompt = prep.prepared
    form = await request.form()

    try:
        experts = _experts_from_form(config, selected_seats, gateway_pick, form, view)
        chair = _resolve_chair(chair_seat, experts)
    except ValueError as e:
        view["error"] = str(e)
        return _templates(request).TemplateResponse(
            request, "new_session.html", context=view, status_code=400
        )

    # Slice A: mode, guards and the optional manual pack. All validated before
    # anything is persisted, so a bad rule never leaves a half-created session.
    try:
        mode_raw = str(form.get("context_mode") or "0").strip()
        try:
            mode = ContextMode(mode_raw)
        except ValueError:
            raise ValueError(f"Unknown context mode {mode_raw!r}.") from None
        never_send, never_redact = _guards_from_form(form)
        pack = await _pack_from_form(form)
        template_fields = _template_fields_from_form(form)
    except ValueError as e:
        view["error"] = str(e)
        return _templates(request).TemplateResponse(
            request, "new_session.html", context=view, status_code=400
        )
    # Dedup against an existing pack, but do NOT persist yet: a later validation
    # failure (prepare / panel cap / chair) must leave zero orphaned rows (A-10).
    pack_is_new = False
    if pack is not None:
        store = _store(request)
        existing = store.find_pack_by_sha256(pack.sha256)
        if existing is not None:
            pack = existing
        else:
            pack_is_new = True
        if mode == ContextMode.BLIND:
            # A blind session with an attached pack would silently ignore it.
            mode = ContextMode.PACK

    if config.provider_mode != "mock" and experts:
        listing = _listing_from_view(view)
        for expert in experts:
            try:
                await participant_for(expert, config.provider_mode).prepare(listing)
            except PrepareError as e:
                view["error"] = str(e)
                return _templates(request).TemplateResponse(
                    request, "new_session.html", context=view, status_code=400
                )

    # Persist the pack only now, immediately before create_session, so every
    # earlier 400 path leaves no row behind.
    if pack is not None and pack_is_new:
        _store(request).save_pack(pack)

    is_anon = anonymity == "on"
    try:
        session = manager.create_session(
            prompt=clean_prompt,
            experts=experts if experts else None,
            anonymity=is_anon,
            chair_seat=chair,
            label_format=label_format.strip() or None,
            context_mode=mode,
            context_pack_id=pack.id if pack is not None else None,
            never_send=never_send,
            never_redact=never_redact,
            **template_fields,
        )
    except (PanelCapExceeded, UnknownSeat) as e:
        if pack is not None and pack_is_new:
            _store(request).delete_pack(pack.id)
        view["error"] = str(e)
        return _templates(request).TemplateResponse(
            request, "new_session.html", context=view, status_code=400
        )

    return RedirectResponse(
        url=path_with_prefix(request, f"/sessions/{session.id}"),
        status_code=303,
    )


# --- Session view (S2/S3/S5/S6/S7) ---

@router.get("/sessions/{session_id}", response_class=HTMLResponse)
async def session_view(request: Request, session_id: str, steno: str = ""):
    """Full session view: takes, curation controls, history. No lost state on refresh."""
    store = _store(request)
    session = store.load(session_id)
    if not session:
        return HTMLResponse("<h1>Session not found</h1>", status_code=404)

    artifacts = _artifact_listing(request, session) if steno else None
    return _render_session(request, session, artifacts=artifacts)


# --- S2: Run next round ---

@router.post("/sessions/{session_id}/round", response_class=HTMLResponse)
async def run_round(request: Request, session_id: str):
    """Execute next round: build packet → call experts → collect takes."""
    manager = _manager(request)

    # BL-015: the lock spans load → run_round → save. A double-tapped "Next
    # Round" is serialized, so the second attempt sees round N committed and is
    # refused by the BL-016 curation gate instead of silently dropping it.
    async with _locked_session(request, session_id) as session:
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)

        if session.status != SessionStatus.ACTIVE:
            return _after_mutation(request, session)

        try:
            config = _config(request)
            if _round_is_background(config, session):
                rnd = manager.arm_round(session)
                request.app.state.supervisor.start(session.id, rnd.number)
                background = True
            else:
                rnd = await manager.run_round(session)
                background = False
        except RoundCapReached:
            return _session_error(
                request, session,
                "Round cap reached. Wrap or summarize the session.",
            )
        except LifecycleError as e:
            # BL-016: engine refused (not active / previous round uncurated).
            # 409 Conflict, not a 500 — the request was well-formed, the state
            # wasn't.
            return _session_error(request, session, str(e), status_code=409)

    # A background round has not finished. The nudge waits until the seats land.
    # Inline mock rounds still nudge as soon as the takes are stored.
    if not background:
        _schedule_nudge(request, session.id, rnd.number)

    return _after_mutation(request, session)


@router.get("/sessions/{session_id}/live", response_class=HTMLResponse)
async def session_live(request: Request, session_id: str):
    """Poll target. htmx swaps the fragment; a plain refresh gets the page."""
    session = _store(request).load(session_id)
    if not session:
        return HTMLResponse("<h1>Session not found</h1>", status_code=404)
    return _render_session(request, session)


@router.post("/sessions/{session_id}/round/cancel", response_class=HTMLResponse)
async def cancel_round(request: Request, session_id: str):
    """Cancel every seat still running in the latest round."""
    async with _locked_session(request, session_id) as session:
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        if session.rounds:
            request.app.state.supervisor.cancel_round(session.id, session.rounds[-1].number)
            # A relay seat has no dispatch task to cancel — land it here.
            if _cancel_relay_takes(session):
                _store(request).save(session)
    return _after_mutation(request, session)


@router.post("/sessions/{session_id}/round/cancel/{seat}", response_class=HTMLResponse)
async def cancel_seat(request: Request, session_id: str, seat: int):
    """Cancel one seat. The others keep running."""
    async with _locked_session(request, session_id) as session:
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        if session.rounds:
            request.app.state.supervisor.cancel_seat(
                session.id, session.rounds[-1].number, seat
            )
            if _cancel_relay_takes(session, seat=seat):
                _store(request).save(session)
    return _after_mutation(request, session)


def _cancel_relay_takes(session, seat: int | None = None) -> bool:
    """Land awaiting_relay takes as cancelled. True when anything changed."""
    changed = False
    for take in session.rounds[-1].takes:
        if take.run_state != "awaiting_relay":
            continue
        if seat is not None and take.seat != seat:
            continue
        take.status = TakeStatus.FAILED
        take.content = f"[ERROR] Expert {take.seat}: cancelled"
        take.run_state = "cancelled"
        take.stop_reason = "cancelled"
        changed = True
    return changed


# --- Slice B §4: web-chat manual relay ---

MAX_RELAY_PASTE_BYTES = 512 * 1024


@router.get("/sessions/{session_id}/relay/{seat}/packet")
async def relay_packet(request: Request, session_id: str, seat: int, download: str = ""):
    """The relay seat's packet, rebuilt fresh — never stored on the take.

    Same per-seat egress filtering as a dispatch. A referenced pack that
    cannot be loaded fails closed: no unfiltered packet is ever served.
    """
    session = _store(request).load(session_id)
    if not session or not session.rounds:
        return HTMLResponse("<h1>Session not found</h1>", status_code=404)
    expert = session.get_expert_by_seat(seat)
    if expert is None or expert.kind != "relay":
        return HTMLResponse("<h1>No relay seat here</h1>", status_code=404)
    rnd = session.rounds[-1]
    pack = (
        _store(request).load_pack(session.context_pack_id)
        if session.context_pack_id else None
    )
    if session.context_pack_id and pack is None:
        return HTMLResponse(
            "<h1>Context pack missing — refused to build the relay packet.</h1>",
            status_code=409,
        )
    packet, _audit = build_packet_for_seat(session, rnd.number, expert, pack=pack)
    headers = {"X-Content-Type-Options": "nosniff"}
    if download:
        headers["Content-Disposition"] = (
            f'attachment; filename="relay-session-{session.id}-r{rnd.number}-seat{seat}.md"'
        )
    return Response(
        content=packet, media_type="text/markdown; charset=utf-8", headers=headers,
    )


@router.post("/sessions/{session_id}/round/relay/{seat}", response_class=HTMLResponse)
async def relay_paste_back(request: Request, session_id: str, seat: int):
    """Land a pasted web-chat reply (or skip the seat) under the session lock.

    The paste goes through the same quarantine + anonymity + exposure pipeline
    as a provider take. When every seat has landed, the fragment swaps to the
    curation view — the human gate stays intact.
    """
    form = await request.form()
    action = str(form.get("relay_action") or "")
    content = str(form.get("relay_content") or "")

    async with _locked_session(request, session_id) as session:
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        if session.status != SessionStatus.ACTIVE:
            return _session_error(
                request, session,
                f"Session is {session.status.value}; relay takes can only land in an active session.",
                status_code=409,
            )
        if not session.rounds:
            return _session_error(request, session, "No round to relay into.", status_code=409)
        rnd = session.rounds[-1]
        if rnd.curation is not None:
            return _session_error(
                request, session,
                "This round is already curated; relay takes cannot land retroactively.",
                status_code=409,
            )
        take = next((t for t in rnd.takes if t.seat == seat), None)
        expert = session.get_expert_by_seat(seat)
        if take is None or expert is None or expert.kind != "relay":
            return _session_error(request, session, "No relay seat here.", status_code=404)
        if take.run_state != "awaiting_relay":
            return _session_error(
                request, session,
                f"Seat {seat} is not awaiting a relay paste.", status_code=409,
            )

        if action == "skip":
            take.status = TakeStatus.FAILED
            take.content = f"[ERROR] Expert {seat}: relay skipped"
            take.run_state = "failed"
            take.stop_reason = "relay_skipped"
            _store(request).save(session)
            return _after_mutation(request, session)

        if len(content.encode("utf-8")) > MAX_RELAY_PASTE_BYTES:
            return _session_error(
                request, session,
                f"Relay paste is too large (max {MAX_RELAY_PASTE_BYTES // 1024} KB).",
                status_code=400,
            )
        if not content.strip():
            return _session_error(
                request, session, "Paste the reply first — an empty take cannot land.",
                status_code=400,
            )

        pack = (
            _store(request).load_pack(session.context_pack_id)
            if session.context_pack_id else None
        )
        if session.context_pack_id and pack is None:
            return _session_error(
                request, session,
                "Context pack missing — refused to land the relay take.",
                status_code=409,
            )

        landed = Take(seat=seat, round_number=rnd.number, content=content)
        landed = quarantine_raw_event_stream(landed)
        other_names: list[str] = []
        for sibling in session.experts:
            if sibling.seat != seat:
                other_names.extend(names_for_seat(sibling))
        landed = apply_anonymity(
            landed, session.anonymity, seat,
            expert=expert, other_names=other_names,
            never_redact=list(session.never_redact or []),
            packs=list(_config(request).identity_packs or []),
        )
        if landed.status != TakeStatus.FAILED:
            landed.status = TakeStatus.KEPT
            landed.run_state = "done"
            landed.restricted_tags_seen = exposure_tags_for_seat(
                session, rnd.number, expert, pack,
            )
        else:
            landed.run_state = "failed"
        for index, existing in enumerate(rnd.takes):
            if existing.seat == seat:
                rnd.takes[index] = landed
                break
        _store(request).save(session)

    return _after_mutation(request, session)


# --- S3: Curation gate ---

@router.post("/sessions/{session_id}/curate", response_class=HTMLResponse)
async def curate(
    request: Request,
    session_id: str,
    comment: str = Form(""),
    exclude_seats: list[str] = Form([]),
    excuse_seats: list[str] = Form([]),
    promote_chair_seat: str = Form(""),
):
    """Apply curation: keep/exclude, excuse, comment, promote-chair."""
    manager = _manager(request)

    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)

        if session.status != SessionStatus.ACTIVE or not session.rounds:
            return _after_mutation(request, session)

        current_rnd = session.rounds[-1]
        all_seats = [t.seat for t in current_rnd.takes]
        try:
            excluded = _seat_list(exclude_seats, "exclude_seats")
            excused = _seat_list(excuse_seats, "excuse_seats")
            promote = _optional_seat(promote_chair_seat, "promote_chair_seat")
        except ValueError as e:
            # S2: a non-numeric exclude/excuse/chair value is a form error.
            return _session_error(request, session, str(e), status_code=400)
        keep = [s for s in all_seats if s not in excluded]

        action = CurationAction(
            round_number=current_rnd.number,
            keep_seats=keep,
            exclude_seats=excluded,
            excuse_seats=excused,
            comment=comment,
            promote_chair_seat=promote,
        )
        try:
            manager.curate(session, action)
        except LifecycleError as e:
            # BL-016: double-tapped curate no longer overwrites the applied
            # curation.
            return _session_error(request, session, str(e), status_code=409)

    return _after_mutation(request, session)


# --- S6: Request summary ---

@router.post("/sessions/{session_id}/summarize", response_class=HTMLResponse)
async def summarize(request: Request, session_id: str):
    """Mark session as summarizing."""
    manager = _manager(request)
    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        try:
            manager.request_summary(session)
        except LifecycleError as e:
            # S1: a wrapped (or otherwise finished) session cannot go back to
            # summarising. 409, not a 500 — same shape as the other lifecycle
            # refusals.
            return _session_error(request, session, str(e), status_code=409)
    return _after_mutation(request, session)


# --- Slice C: real chair synthesis (BL-018) ---

MAX_CHAIR_INSTRUCTIONS = 4000


def _safe_header_filename(value: str) -> str:
    """Keep Content-Disposition filenames safe against quotes/newlines/paths (SC-06)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", value or "artifact")


@router.post("/sessions/{session_id}/chair/synthesize", response_class=HTMLResponse)
async def chair_synthesize(request: Request, session_id: str):
    """Arm one explicit chair synthesis. Never automatic — the human asks."""
    form = await request.form()
    seat_raw = str(form.get("chair_seat") or "").strip()
    instructions = str(form.get("instructions") or "")[:MAX_CHAIR_INSTRUCTIONS]
    manager = _manager(request)
    config = _config(request)
    steno = False
    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        try:
            chair_seat = _optional_seat(seat_raw, "chair_seat")
        except ValueError as e:
            return _session_error(request, session, str(e), status_code=400)
        pack = (
            _store(request).load_pack(session.context_pack_id)
            if session.context_pack_id else None
        )
        try:
            cs, chair, packet = manager.arm_chair_synthesis(
                session, chair_seat=chair_seat, instructions=instructions, pack=pack,
            )
        except UnknownSeat as e:
            return _session_error(request, session, str(e), status_code=400)
        except LifecycleError as e:
            # WRAPPED/ACTIVE, an already-running chair, or a missing pack: the
            # request was well-formed, the state wasn't. 409, never a 500.
            return _session_error(request, session, str(e), status_code=409)
        # A relay chair owes a paste: nothing dispatches and no artifact is
        # written until the supervisor lands it.
        if cs.status != "awaiting_relay":
            if config.provider_mode == "mock" and (chair.kind or "model") == "mock":
                manager.run_chair_synthesis_inline(session, chair, packet)
                steno = True
            else:
                request.app.state.supervisor.start_chair(
                    session.id, chair.seat, packet, run_id=cs.run_id,
                )
    return _after_mutation(request, session, steno=steno)


@router.post("/sessions/{session_id}/chair/cancel", response_class=HTMLResponse)
async def chair_cancel(request: Request, session_id: str):
    """Cancel the chair synthesis in flight (or owed as a relay paste)."""
    manager = _manager(request)
    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        if session.status != SessionStatus.SUMMARIZING:
            return _session_error(
                request, session,
                f"Session is {session.status.value}; a finished session is final "
                f"and has no chair synthesis to cancel.",
                status_code=409,
            )
        cs = session.chair_synthesis
        if cs is not None and cs.status in ("queued", "running", "awaiting_relay"):
            request.app.state.supervisor.cancel_chair(session.id, run_id=cs.run_id)
            cs.status = "cancelled"
            cs.stop_reason = "cancelled"
            cs.error = "Cancelled by supervisor."
            cs.completed_at = _utcnow()
            _store(request).save(session)
            manager.write_artifacts(session)
    return _after_mutation(request, session)


@router.get("/sessions/{session_id}/chair/packet")
async def chair_packet(request: Request, session_id: str, download: str = ""):
    """The chair relay packet, rebuilt fresh — never stored in SQLite."""
    session = _store(request).load(session_id)
    if not session:
        return HTMLResponse("<h1>Session not found</h1>", status_code=404)
    cs = session.chair_synthesis
    if cs is None or cs.status != "awaiting_relay":
        return HTMLResponse("<h1>No chair relay awaiting a paste</h1>", status_code=404)
    chair = session.get_expert_by_seat(cs.chair_seat)
    if chair is None:
        return HTMLResponse("<h1>No chair seat here</h1>", status_code=404)
    pack = (
        _store(request).load_pack(session.context_pack_id)
        if session.context_pack_id else None
    )
    if session.context_pack_id and pack is None:
        return HTMLResponse(
            "<h1>Context pack missing — refused to build the chair packet.</h1>",
            status_code=409,
        )
    packet, _audit = build_chair_packet(
        session, chair, pack=pack, instructions=cs.instructions,
    )
    headers = {"X-Content-Type-Options": "nosniff"}
    if download:
        safe_name = _safe_header_filename(f"chair-session-{session.id}.md")
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return Response(
        content=packet, media_type="text/markdown; charset=utf-8", headers=headers,
    )


@router.post("/sessions/{session_id}/chair/relay", response_class=HTMLResponse)
async def chair_relay(request: Request, session_id: str):
    """Land a pasted web-chat chair synthesis (or skip it) under the lock."""
    form = await request.form()
    action = str(form.get("relay_action") or "")
    content = str(form.get("chair_relay_content") or "")
    manager = _manager(request)
    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        if session.status != SessionStatus.SUMMARIZING:
            return _session_error(
                request, session,
                f"Session is {session.status.value}; a chair paste can only land "
                f"on a session marked for summary.",
                status_code=409,
            )
        cs = session.chair_synthesis
        if cs is None or cs.status != "awaiting_relay":
            return _session_error(
                request, session, "No chair synthesis is awaiting a relay paste.",
                status_code=409,
            )
        if action == "skip":
            cs.status = "cancelled"
            cs.stop_reason = "relay_skipped"
            cs.error = "Chair relay skipped."
            cs.completed_at = _utcnow()
            _store(request).save(session)
            manager.write_artifacts(session)
            return _after_mutation(request, session)
        if len(content.encode("utf-8")) > MAX_RELAY_PASTE_BYTES:
            return _session_error(
                request, session,
                f"Chair paste is too large (max {MAX_RELAY_PASTE_BYTES // 1024} KB).",
                status_code=400,
            )
        if not content.strip():
            return _session_error(
                request, session, "Paste the synthesis first — an empty one cannot land.",
                status_code=400,
            )
        probe = quarantine_raw_event_stream(Take(
            seat=cs.chair_seat,
            round_number=session.current_round_number,
            content=content,
        ))
        if probe.status == TakeStatus.FAILED:
            cs.status = "failed"
            cs.content = probe.content
            cs.supervisor_only = probe.supervisor_only
            cs.error = probe.content
        else:
            cs.status = "done"
            cs.content = content
            cs.error = ""
        cs.completed_at = _utcnow()
        _store(request).save(session)
        manager.write_artifacts(session)
    return _after_mutation(request, session, steno=True)


@router.get("/sessions/{session_id}/chair/export.md")
async def chair_export(request: Request, session_id: str):
    """Download the scrubbed chair handoff. Only a completed synthesis exports."""
    session = _store(request).load(session_id)
    if not session:
        return HTMLResponse("<h1>Session not found</h1>", status_code=404)
    cs = session.chair_synthesis
    if cs is None or not cs.is_done:
        return HTMLResponse("<h1>No completed chair synthesis</h1>", status_code=404)
    pack = (
        _store(request).load_pack(session.context_pack_id)
        if session.context_pack_id else None
    )
    steno_obj = getattr(request.app.state, "stenographer", None)
    stem = artifact_stem(session, steno_obj.machine if steno_obj else None)
    safe_name = _safe_header_filename(f"{stem}-synthesis.md")
    return Response(
        content=build_chair_synthesis(session, pack=pack),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- S7: Wrap / converge ---

@router.post("/sessions/{session_id}/wrap", response_class=HTMLResponse)
async def wrap(request: Request, session_id: str):
    """Wrap the session (converge). Stenographer writes the durable record."""
    manager = _manager(request)
    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        try:
            manager.wrap_session(session)
        except LifecycleError as e:
            # S1: wrapping a finished session must not rewrite the minutes.
            # The lock was taken to refuse the call; a session that is already
            # wrapped still must not keep that lock (S6).
            if session.status == SessionStatus.WRAPPED:
                request.app.state.locks.evict(session.id)
            return _session_error(request, session, str(e), status_code=409)
    # steno=True: the wrap wrote artifacts, so the fragment must carry the
    # "Minutes written" card itself — on the htmx path there is no navigation
    # to re-read `?steno=1` from.
    return _after_mutation(request, session, steno=True)


# --- Stenographer: write markdown record on demand (Phase 3) ---

@router.post("/sessions/{session_id}/steno", response_class=HTMLResponse)
async def write_minutes(request: Request, session_id: str):
    """Write the transcript/minutes/decisions/attribution set to the repo tree.

    Commit remains a human action in v1 — this only writes files.
    """
    manager = _manager(request)
    # Locked too: concurrent writes would race on the same artifact filenames.
    async with _locked_session(request, session_id) as session:  # BL-015
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        manager.write_artifacts(session)
    return _after_mutation(request, session, steno=True)


# --- Anonymity toggle ---

@router.post("/sessions/{session_id}/anonymity", response_class=HTMLResponse)
async def toggle_anonymity(request: Request, session_id: str):
    """Toggle anonymity on/off for the session."""
    store = _store(request)
    # BL-015: a bare read-modify-write — exactly the shape that loses updates.
    async with _locked_session(request, session_id) as session:
        if not session:
            return HTMLResponse("<h1>Session not found</h1>", status_code=404)
        session.anonymity = not session.anonymity
        session.anonymity_log.append({
            "on": session.anonymity,
            "after_round": session.current_round_number,
            "at": _utcnow(),
        })
        store.save(session)
    return _after_mutation(request, session)


# --- Slice B §3: picker preferences ---

@router.post("/picker-prefs", response_class=HTMLResponse)
async def picker_prefs(request: Request):
    """Toggle favorite/hidden for one picker key. Plain form, 303 back."""
    form = await request.form()
    key = str(form.get("pref_key") or "").strip()
    action = str(form.get("pref_action") or "")
    # Single-button encoding: the picker rows live inside the create-session
    # form, so their pref buttons submit an external form via the HTML `form`
    # attribute. One button must carry both values — "favorite:<key>".
    if not key and ":" in action:
        action, _, key = action.partition(":")
        key = key.strip()
    if (
        not key
        or len(key) > 200
        or action not in ("favorite", "hidden")
        or not _PICKER_KEY_RE.match(key)
    ):
        return HTMLResponse("<h1>Bad picker preference</h1>", status_code=400)
    store = _store(request)
    current = store.get_picker_prefs().get(key, {})
    try:
        if action == "favorite":
            store.set_picker_pref(key, favorite=not current.get("favorite", False))
        else:
            store.set_picker_pref(key, hidden=not current.get("hidden", False))
    except ValueError:
        return HTMLResponse("<h1>Picker preferences limit reached</h1>", status_code=400)
    return RedirectResponse(
        url=path_with_prefix(request, "/sessions/new"), status_code=303,
    )


# --- Slice B §2: session templates ---

def _template_dict_from_form(form, template_id: str | None = None) -> dict:
    """Assemble the wire dict from the template form. Validation is separate."""
    panel_raw = str(form.get("default_panel") or "").strip()
    panel: list = []
    if panel_raw:
        if len(panel_raw.encode("utf-8")) > MAX_PANEL_YAML_BYTES:
            raise ValueError("default_panel is too large (limit 32 KB).")
        try:
            parsed = safe_load_no_alias(panel_raw)
        except (yaml.YAMLError, RecursionError):
            raise ValueError("default_panel is not valid YAML/JSON.") from None
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            raise ValueError("default_panel must be a list of slot objects.")
        panel = parsed

    def lines(key: str) -> list[str]:
        return [
            line.strip()
            for line in str(form.get(key) or "").splitlines()
            if line.strip()
        ]

    return {
        "id": template_id if template_id is not None else str(form.get("id") or "").strip(),
        "name": str(form.get("name") or ""),
        "description": str(form.get("description") or ""),
        "context_mode": str(form.get("context_mode") or "0"),
        "write_policy": str(form.get("write_policy") or "none"),
        "packet_format": str(form.get("packet_format") or "combined"),
        "opening_preamble": str(form.get("opening_preamble") or ""),
        "procedure_rules": str(form.get("procedure_rules") or ""),
        "default_panel": panel,
        "secretary_default": str(form.get("secretary_default") or ""),
        "chair_default": str(form.get("chair_default") or ""),
        "anonymity_default": form.get("anonymity_default") == "on",
        "max_rounds": str(form.get("max_rounds") or "10"),
        "verbatim_rounds": str(form.get("verbatim_rounds") or "2"),
        "per_seat_timeout_s": str(form.get("per_seat_timeout_s") or "").strip() or None,
        "never_redact": lines("never_redact"),
        "never_send": lines("never_send"),
        "output_artifact_template": str(form.get("output_artifact_template") or ""),
        "is_builtin": form.get("is_builtin") == "on",
    }


def _export_response(text: str, filename: str, fmt: str) -> Response:
    media = "application/json" if fmt == "json" else "application/x-yaml"
    return Response(
        content=text,
        media_type=f"{media}; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/templates", response_class=HTMLResponse)
async def templates_list(request: Request):
    return _templates(request).TemplateResponse(request, "templates.html", context={
        "templates": _store(request).list_templates(),
        "error": None,
    })


@router.get("/templates/new", response_class=HTMLResponse)
async def template_new(request: Request):
    return _templates(request).TemplateResponse(request, "template_form.html", context={
        "template": None, "error": None,
    })


@router.post("/templates", response_class=HTMLResponse)
async def template_create(request: Request):
    form = await request.form()
    try:
        tpl = validate_template_dict(_template_dict_from_form(form))
    except (ValueError, TemplateError) as e:
        return _templates(request).TemplateResponse(request, "template_form.html", context={
            "template": None, "error": str(e),
        }, status_code=400)
    if _store(request).load_template(tpl.id) is not None:
        return _templates(request).TemplateResponse(request, "template_form.html", context={
            "template": None,
            "error": f"A template with id {tpl.id!r} already exists. Edit it or pick another id.",
        }, status_code=400)
    tpl.is_builtin = False
    _store(request).save_template(tpl)
    return RedirectResponse(url=path_with_prefix(request, "/templates"), status_code=303)


@router.post("/templates/import", response_class=HTMLResponse)
async def templates_import(request: Request):
    """Bounded multipart upload OR pasted text. Upserts by id."""
    form = await request.form()
    raw: bytes = b""
    upload = form.get("template_file")
    if upload is not None and getattr(upload, "filename", ""):
        raw = await upload.read(MAX_TEMPLATE_IMPORT_BYTES + 1)
    else:
        raw = str(form.get("template_paste") or "").encode("utf-8")
    try:
        templates = parse_templates_payload(raw)
    except (ValueError, TemplateError) as e:
        return _templates(request).TemplateResponse(request, "templates.html", context={
            "templates": _store(request).list_templates(), "error": str(e),
        }, status_code=400)
    store = _store(request)
    for tpl in templates:
        existing = store.load_template(tpl.id)
        if existing is not None:
            tpl.created_at = existing.created_at
        store.save_template(tpl)
    return RedirectResponse(url=path_with_prefix(request, "/templates"), status_code=303)


@router.post("/templates/restore-starters", response_class=HTMLResponse)
async def templates_restore_starters(request: Request):
    seed_starter_templates(_store(request), overwrite=True)
    return RedirectResponse(url=path_with_prefix(request, "/templates"), status_code=303)


@router.get("/templates/export.{fmt}")
async def templates_export_bundle(request: Request, fmt: str):
    if fmt not in ("yaml", "json"):
        return HTMLResponse("<h1>Unknown export format</h1>", status_code=404)
    templates = _store(request).list_templates()
    text = export_bundle_json(templates) if fmt == "json" else export_bundle_yaml(templates)
    return _export_response(text, f"conference-templates.{fmt}", fmt)


@router.get("/templates/{template_id}/edit", response_class=HTMLResponse)
async def template_edit(request: Request, template_id: str):
    tpl = _store(request).load_template(template_id)
    if tpl is None:
        return HTMLResponse("<h1>Template not found</h1>", status_code=404)
    return _templates(request).TemplateResponse(request, "template_form.html", context={
        "template": tpl, "error": None,
    })


@router.post("/templates/{template_id}", response_class=HTMLResponse)
async def template_update(request: Request, template_id: str):
    store = _store(request)
    existing = store.load_template(template_id)
    if existing is None:
        return HTMLResponse("<h1>Template not found</h1>", status_code=404)
    form = await request.form()
    try:
        tpl = validate_template_dict(_template_dict_from_form(form, template_id))
    except (ValueError, TemplateError) as e:
        return _templates(request).TemplateResponse(request, "template_form.html", context={
            "template": existing, "error": str(e),
        }, status_code=400)
    tpl.created_at = existing.created_at
    tpl.is_builtin = existing.is_builtin
    store.save_template(tpl)
    return RedirectResponse(url=path_with_prefix(request, "/templates"), status_code=303)


@router.post("/templates/{template_id}/delete", response_class=HTMLResponse)
async def template_delete(request: Request, template_id: str):
    _store(request).delete_template(template_id)
    return RedirectResponse(url=path_with_prefix(request, "/templates"), status_code=303)


@router.post("/templates/{template_id}/duplicate", response_class=HTMLResponse)
async def template_duplicate(request: Request, template_id: str):
    store = _store(request)
    source = store.load_template(template_id)
    if source is None:
        return HTMLResponse("<h1>Template not found</h1>", status_code=404)
    suffix = 1
    while True:
        tag = "-copy" if suffix == 1 else f"-copy-{suffix}"
        base = source.id[: 64 - len(tag)].rstrip("-_") or "t"
        new_id = f"{base}{tag}"
        if store.load_template(new_id) is None:
            break
        suffix += 1
    import copy as _copy
    clone = _copy.deepcopy(source)
    clone.id = new_id
    clone.name = f"{source.name} (copy)"[:120]
    clone.is_builtin = False
    clone.created_at = _utcnow()
    clone.updated_at = _utcnow()
    store.save_template(clone)
    return RedirectResponse(url=path_with_prefix(request, "/templates"), status_code=303)


@router.get("/templates/{template_id}/export.{fmt}")
async def template_export(request: Request, template_id: str, fmt: str):
    if fmt not in ("yaml", "json"):
        return HTMLResponse("<h1>Unknown export format</h1>", status_code=404)
    tpl = _store(request).load_template(template_id)
    if tpl is None:
        return HTMLResponse("<h1>Template not found</h1>", status_code=404)
    text = export_template_json(tpl) if fmt == "json" else export_template_yaml(tpl)
    return _export_response(text, f"{tpl.id}.{fmt}", fmt)


# --- Helpers ---

def _schedule_nudge(request: Request, session_id: str, round_number: int) -> None:
    """Fire the Telegram nudge without blocking the round response.

    The send has its own timeout. A hung nudge cannot hold the HTTP request,
    and a failure is discarded. Cancellation of this process is re-raised.
    """
    nudge = getattr(request.app.state, "nudge", None)
    if nudge is None or not nudge.enabled:
        return
    timeout = float(getattr(nudge, "timeout", 5.0) or 5.0)

    async def _send() -> None:
        try:
            await asyncio.wait_for(
                nudge.notify_round_complete(session_id, round_number),
                timeout=timeout,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    task = asyncio.create_task(_send())
    pending = getattr(request.app.state, "background_tasks", None)
    if pending is None:
        pending = set()
        request.app.state.background_tasks = pending
    pending.add(task)
    task.add_done_callback(pending.discard)


def _is_htmx(request: Request) -> bool:
    """True when htmx issued this request (BL-025)."""
    return request.headers.get("HX-Request", "").lower() == "true"


def _artifact_listing(request: Request, session) -> dict:
    """The 'Minutes written' card's data — files the stenographer just wrote."""
    steno_obj = getattr(request.app.state, "stenographer", None)
    stem = artifact_stem(session, steno_obj.machine if steno_obj else None)
    files = [
        f"{stem}.md",
        f"{stem}-minutes.md",
        f"{stem}-decisions.md",
        f"{stem}-attribution.md",
    ]
    cs = session.chair_synthesis
    if cs is not None and cs.status == "done" and cs.content.strip():
        files.append(f"{stem}-synthesis.md")
    return {"dir": _config(request).artifacts_dir, "files": files}


def _session_context(request: Request, session, error=None, artifacts=None) -> dict:
    """The one place the session view's template context is assembled."""
    store = _store(request)
    pack = store.load_pack(session.context_pack_id) if session.context_pack_id else None

    # Supervisor view: the human sees real labels and full minute text; the
    # packet the seats get is the anonymised render elsewhere.
    structured_minutes = []
    egress_notes = []
    for rnd in session.rounds:
        minutes = rnd.minutes
        if minutes is None and rnd.curation is not None:
            minutes = extract_deterministic_minutes(rnd, session)
        if minutes is not None:
            lines = render_round_minutes(minutes, session, supervisor_view=True)
            if lines:
                structured_minutes.append({"round": rnd.number, "lines": lines})
        if rnd.egress_audit:
            seats = sorted({a["seat"] for a in rnd.egress_audit if a.get("seat") is not None})
            egress_notes.append({
                "round": rnd.number,
                "count": len(rnd.egress_audit),
                "seats": seats,
            })

    # Slice B §4: relay packets are rebuilt on every render, never stored.
    # A missing referenced pack fails closed — the card gets no packet text.
    running = round_in_progress(session)
    # A provider chair polls live too; a chair waiting for a paste never does.
    provider_running = provider_round_running(session) or chair_provider_running(session)
    relay_packets: dict[int, str] = {}
    if running and session.rounds:
        rnd = session.rounds[-1]
        for take in rnd.takes:
            if take.run_state != "awaiting_relay":
                continue
            expert = session.get_expert_by_seat(take.seat)
            if expert is None:
                continue
            if session.context_pack_id and pack is None:
                relay_packets[take.seat] = ""
                continue
            packet, _audit = build_packet_for_seat(session, rnd.number, expert, pack=pack)
            relay_packets[take.seat] = packet

    # Slice C: the chair relay packet is rebuilt on every render too, so a
    # copy/download always reflects the current anonymity and egress settings.
    chair_relay_packet = ""
    cs = session.chair_synthesis
    if cs is not None and cs.status == "awaiting_relay":
        chair = session.get_expert_by_seat(cs.chair_seat)
        if chair is not None and not (session.context_pack_id and pack is None):
            chair_relay_packet, _audit = build_chair_packet(
                session, chair, pack=pack, instructions=cs.instructions,
            )

    return {
        "session": session,
        "current_round": session.rounds[-1] if session.rounds else None,
        "needs_curation": _needs_curation(session),
        "round_running": running,
        "provider_running": provider_running,
        "error": error,
        "artifacts": artifacts,
        "context_pack": pack,
        "mode_badge": _MODE_BADGES.get(session.context_mode.value, "Mode ?"),
        "structured_minutes": structured_minutes,
        "egress_notes": egress_notes,
        "relay_packets": relay_packets,
        "chair_running": chair_synthesis_in_progress(session),
        "chair_relay_packet": chair_relay_packet,
    }


def _render_session(request: Request, session, *, error=None, artifacts=None,
                    status_code: int = 200):
    """Render the session — fragment for htmx, whole page otherwise."""
    template = "_session_body.html" if _is_htmx(request) else "session.html"
    return _templates(request).TemplateResponse(
        request, template,
        context=_session_context(request, session, error=error, artifacts=artifacts),
        status_code=status_code,
    )


def _after_mutation(request: Request, session, *, steno: bool = False):
    """Standard reply after a successful mutation.

    htmx gets the fresh fragment; everyone else gets the 303 they always got.
    """
    if _is_htmx(request):
        artifacts = _artifact_listing(request, session) if steno else None
        return _render_session(request, session, artifacts=artifacts)
    suffix = "?steno=1" if steno else ""
    return RedirectResponse(
        url=path_with_prefix(request, f"/sessions/{session.id}{suffix}"),
        status_code=303,
    )


def _session_error(request: Request, session, message: str, status_code: int = 200):
    """Re-render the session view with an error banner instead of a 500.

    BL-025: the htmx path answers **200**, not 409. htmx does not swap non-2xx
    responses, so a 409 here would make a refused action do nothing visible at
    all — no banner, no feedback — which is worse than the full-page reload it
    replaced. The refusal is still carried, in the rendered error banner. The
    non-HX path keeps its 409 for API-shaped callers and for the tests that
    assert it.
    """
    if _is_htmx(request):
        status_code = 200
    return _render_session(request, session, error=message, status_code=status_code)


def _needs_curation(session) -> bool:
    """True if the latest round has landed and has no curation yet."""
    if not session.rounds:
        return False
    if round_in_progress(session):
        return False
    last = session.rounds[-1]
    return last.curation is None and session.status == SessionStatus.ACTIVE


def _example_blocks_live(config) -> bool:
    return bool(getattr(config, "loaded_example_config", False)) and config.provider_mode != "mock"


def _round_is_background(config, session) -> bool:
    """Mock rounds stay inline. Any live seat returns immediately.

    Slice B §4: a relay seat always backgrounds the round — the page must
    return so the supervisor can copy the packet and paste the reply, even
    when every other seat is a mock.
    """
    if any((expert.kind or "model") == "relay" for expert in session.active_experts):
        return True
    if config.provider_mode == "mock":
        return False
    return any((expert.kind or "model") != "mock" for expert in session.active_experts)


async def _gateway_listing(request: Request):
    config = _config(request)
    if not getattr(config, "gateway_opt_in", False):
        return None
    payload = getattr(request.app.state, "machines_payload", None)
    client = getattr(request.app.state, "gateway", None)
    if payload is None and client is None:
        return None
    if payload is None:
        try:
            payload = await client.list_machines()
        except Exception:
            return None
    return offers_from_machines(payload)


async def _new_session_context(request: Request, error: str | None = None) -> dict:
    config = _config(request)
    store = _store(request)
    blocked = _example_blocks_live(config)
    listing = None if blocked else await _gateway_listing(request)
    offers = [] if listing is None else listing.offers
    prefs = store.get_picker_prefs()

    # Slice B §3: group offers by machine; favorites float to their own group,
    # hidden surfaces collapse into a drawer. Counts cover every non-hidden
    # offer of the machine, favorites included.
    groups: dict[str, dict] = {}
    favorites: list[dict] = []
    hidden: list[dict] = []
    panel_rows: list[dict] = []
    for expert in ([] if blocked else config.panel):
        key = f"panel~{expert.seat}"
        pref = prefs.get(key, {})
        row = {
            "kind": "panel", "expert": expert, "key": key,
            "favorite": bool(pref.get("favorite")), "hidden": bool(pref.get("hidden")),
        }
        if row["hidden"]:
            hidden.append(row)
        elif row["favorite"]:
            favorites.append(row)
        else:
            panel_rows.append(row)
    for offer in offers:
        pref = prefs.get(offer.key, {})
        row = {
            "kind": "gateway", "offer": offer, "key": offer.key,
            "favorite": bool(pref.get("favorite")), "hidden": bool(pref.get("hidden")),
        }
        if row["hidden"]:
            hidden.append(row)
            continue
        group = groups.setdefault(offer.machine_id, {
            "machine_id": offer.machine_id,
            "label": offer.machine_label,
            "rows": [], "live": 0, "total": 0,
        })
        group["total"] += 1
        if offer.live:
            group["live"] += 1
        if row["favorite"]:
            favorites.append(row)
        else:
            group["rows"].append(row)

    return {
        "panel": [] if blocked else config.panel,
        "panel_rows": panel_rows,
        "gateway_offers": offers,
        "gateway_send_room": False if listing is None else listing.send_room,
        "offer_groups": list(groups.values()),
        "favorite_rows": favorites,
        "hidden_rows": hidden,
        "max_experts": config.max_experts,
        "anonymity_default": config.anonymity_default,
        "label_format": config.label_format,
        "example_blocked": blocked,
        "error": error,
        "templates": store.list_templates(),
        "template": None,
    }


def _listing_from_view(view: dict):
    """A listing-shaped object for prepare(), built from the offers just shown."""
    offers = view.get("gateway_offers") or []
    if not offers:
        return None

    class _Listing:
        pass

    listing = _Listing()
    listing.offers = offers
    listing.send_room = bool(view.get("gateway_send_room"))
    return listing


def _relay_labels_from_form(form) -> list[str]:
    """Slice B §4: 0–2 web-chat relay seats, comma/newline separated."""
    labels = [
        part.strip()
        for part in re.split(r"[,\n]", str(form.get("relay_labels") or ""))
        if part.strip()
    ]
    if len(labels) > 2:
        raise ValueError("At most 2 relay seats per session.")
    return [label[:80] for label in labels]


def _experts_from_form(config, selected_seats, gateway_pick, form, view) -> list | None:
    """None means 'use the config panel'. A list is the chosen seats."""
    relay_labels = _relay_labels_from_form(form)
    if not selected_seats and not gateway_pick and not relay_labels:
        return None
    experts: list[Expert] = []
    for raw in selected_seats:
        match = next((e for e in config.panel if str(e.seat) == str(raw)), None)
        if match is None:
            continue
        expert = copy.deepcopy(match)
        timeout = _optional_timeout(form.get(f"timeout_seat_{expert.seat}"))
        if timeout is not None:
            expert.options = dict(expert.options or {})
            expert.options["timeout_s"] = timeout
        experts.append(expert)

    offers = {offer.key: offer for offer in (view.get("gateway_offers") or [])}
    send_room = bool(view.get("gateway_send_room"))
    used = {expert.seat for expert in experts}
    next_seat = max(used, default=0) + 1
    for key in gateway_pick:
        offer = offers.get(key)
        if offer is None or not offer.selectable:
            raise ValueError(
                f"Gateway surface {key} is offline or not offered and cannot be selected."
            )
        timeout = _optional_timeout(form.get(f"timeout_{key}"))
        if timeout is None:
            timeout = 600.0
        label = f"{offer.machine_label} · {offer.label}"
        experts.append(Expert(
            seat=next_seat,
            alias=label,
            model=offer.model_id or "",
            kind="gateway",
            options={
                "machine_id": offer.machine_id,
                "surface_id": offer.surface_id,
                "timeout_s": timeout,
                "send_room": send_room,
                "label": label,
                "machine_label": offer.machine_label,
                "model_id": offer.model_id,
                "vendor": offer.vendor,
            },
        ))
        next_seat += 1
    for label in relay_labels:
        experts.append(Expert(
            seat=next_seat,
            alias=label,
            model="web-chat",
            kind="relay",
            options={"label": label},
        ))
        next_seat += 1
    if len(experts) > config.max_experts:
        raise ValueError(
            f"Panel has {len(experts)} experts; max is {config.max_experts}."
        )
    return experts


def _resolve_chair(chair_raw: str, experts: list | None) -> int | None:
    """Slice B §3: any available seat can be the initial chair.

    Numeric values name a config/panel seat; ``gw:<machine>~<surface>`` names
    a selected Gateway seat; ``relay:<n>`` names the n-th selected relay seat.
    Everything resolves to a real Expert.seat before create_session, so the
    ghost-chair refusal still holds.
    """
    raw = (chair_raw or "").strip()
    if not raw:
        return None
    if raw.startswith("gw:"):
        key = raw[3:]
        for expert in experts or []:
            if expert.kind != "gateway":
                continue
            opts = expert.options or {}
            if f"{opts.get('machine_id')}~{opts.get('surface_id')}" == key:
                return expert.seat
        raise ValueError(
            "chair_seat: that Gateway surface is not on the panel — select it first."
        )
    if raw.startswith("relay:"):
        try:
            index = int(raw[6:])
        except ValueError:
            raise ValueError("chair_seat: relay chair must be relay:1 or relay:2.") from None
        relays = [e for e in (experts or []) if e.kind == "relay"]
        if 1 <= index <= len(relays):
            return relays[index - 1].seat
        raise ValueError("chair_seat: that relay seat is not on the panel.")
    return _optional_seat(raw, "chair_seat")


def _template_fields_from_form(form) -> dict:
    """Slice B §2: the template-derived session fields, validated."""
    fields: dict = {}
    template_id = str(form.get("template_id") or "").strip()
    if template_id:
        fields["template_id"] = template_id
    for key in ("opening_preamble", "procedure_rules", "secretary_default",
                "output_artifact_template"):
        value = str(form.get(key) or "")
        if value:
            fields[key] = value
    raw_rounds = str(form.get("max_rounds") or "").strip()
    if raw_rounds:
        try:
            max_rounds = int(raw_rounds)
        except ValueError:
            raise ValueError("max_rounds must be a whole number.") from None
        if not 1 <= max_rounds <= 50:
            raise ValueError("max_rounds must be between 1 and 50.")
        fields["max_rounds"] = max_rounds
    raw_verbatim = str(form.get("verbatim_rounds") or "").strip()
    if raw_verbatim:
        try:
            verbatim = int(raw_verbatim)
        except ValueError:
            raise ValueError("verbatim_rounds must be a whole number.") from None
        if not 0 <= verbatim <= 20:
            raise ValueError("verbatim_rounds must be between 0 and 20.")
        fields["verbatim_rounds"] = verbatim
    raw_format = str(form.get("packet_format") or "").strip()
    if raw_format:
        try:
            fields["packet_format"] = PacketFormat(raw_format)
        except ValueError:
            raise ValueError("packet_format must be combined or per_take.") from None
    return fields


def _optional_timeout(raw) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("timeout must be a number of seconds.") from None
    if value <= 0:
        return None
    return min(value, 1200.0)
