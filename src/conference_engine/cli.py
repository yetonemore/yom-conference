"""CLI interface for the Conference engine - Phase 1 CLI + Phase 2 web UI."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from conference_engine import __version__
from conference_engine.config import access_token_is_weak, load_config
from conference_engine.curation import default_curation
from conference_engine.models import CurationAction, PacketFormat, SessionStatus
from conference_engine.resource_log import ResourceLogger
from conference_engine.round_manager import LifecycleError, RoundCapReached, RoundManager
from conference_engine.session_store import SessionStore
from conference_engine.stenographer import Stenographer


EXAMPLE_CONFIG_LINE = (
    "WARNING: config.yaml is absent; loaded config.example.yaml."
)


def announce_example_config(config) -> None:
    """One visible line when the example file stood in for config.yaml (S7)."""
    if getattr(config, "loaded_example_config", False):
        print(EXAMPLE_CONFIG_LINE, file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="conference",
        description="Conference engine",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--db", default="sessions/conference.db", help="SQLite DB path")

    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Run an interactive conference session")
    run_p.add_argument("prompt", help="Opening prompt for the session")
    run_p.add_argument("--rounds", type=int, default=None)
    run_p.add_argument("--anonymity", choices=["on", "off"], default=None)
    run_p.add_argument("--format", choices=["combined", "per_take"], default=None)
    run_p.add_argument("--auto-curate", action="store_true",
                       help="Auto-keep all takes")

    demo_p = sub.add_parser("demo", help="Run a scripted N-round demo with mock providers")
    demo_p.add_argument("--rounds", type=int, default=3)
    demo_p.add_argument("--prompt",
                        default="How should we architect a REST API for a todo app?")

    serve_p = sub.add_parser("serve", help="Launch the phone-first web UI (Phase 2)")
    serve_p.add_argument("--host", default=None, help="Bind host (default: from config/env)")
    serve_p.add_argument("--port", type=int, default=None, help="Bind port (default: from config/env)")
    serve_p.add_argument("--reload", action="store_true", help="Dev auto-reload")

    link_p = sub.add_parser(
        "unlock-link",
        help="Mint a one-tap unlock link (single use, default 10 minutes)",
    )
    link_p.add_argument(
        "--ttl",
        type=int,
        default=600,
        help="Seconds the link stays valid (default 600, maximum 900)",
    )

    steno_p = sub.add_parser("steno", help="Write the markdown record for a stored session (Phase 3)")
    steno_p.add_argument("session_id", help="Session id to compile artifacts for")

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    config = load_config(args.config)

    if args.command == "unlock-link":
        _cmd_unlock_link(args, config)
        return

    store = SessionStore(args.db)

    if args.command == "run":
        asyncio.run(_cmd_run(args, config, store))
    elif args.command == "demo":
        asyncio.run(_cmd_demo(args, config, store))
    elif args.command == "steno":
        _cmd_steno(args, config, store)
    elif args.command == "serve":
        _cmd_serve(args, config)
        return  # serve blocks; no store.close() needed here

    store.close()


async def _cmd_run(args, config, store: SessionStore) -> None:
    if args.rounds:
        config.max_rounds = args.rounds
    if args.anonymity:
        config.anonymity_default = args.anonymity == "on"
    if args.format:
        config.packet_format = PacketFormat.PER_TAKE if args.format == "per_take" else PacketFormat.COMBINED

    manager = RoundManager(
        config, store,
        stenographer=Stenographer(config.artifacts_dir),
        resource_logger=ResourceLogger(config.resource_log_dir),
    )
    session = manager.create_session(prompt=args.prompt)

    sep = "=" * 60
    anon_str = "ON" if session.anonymity else "OFF"
    print(f"\n{sep}")
    print(f"CONFERENCE SESSION {session.id}")
    print(f"Experts: {[e.alias for e in session.active_experts]}")
    print(f"Anonymity: {anon_str}")
    print(f"Packet format: {session.packet_format.value}")
    print(f"Max rounds: {session.max_rounds}")
    print(f"{sep}\n")

    while not session.at_round_cap:
        round_number = session.current_round_number + 1
        print(f"\n--- ROUND {round_number} ---")
        print("Calling experts...")

        rnd = await manager.run_round(session)

        for take in rnd.takes:
            label = take.anonymous_label if session.anonymity else session.answer_label(take.seat)
            print(f"\n[{label}] (seat {take.seat}):")
            print(take.content[:500])

        if args.auto_curate:
            action = default_curation(round_number)
            print("\n[Auto-curation: keeping all takes]")
            manager.curate(session, action)
        else:
            # QDR review 2026-07-25: a refused curation (e.g. "excuse 9" for a
            # seat nobody holds) must re-prompt, not crash a paid session.
            while True:
                action = _interactive_curation(session, round_number)
                try:
                    manager.curate(session, action)
                    break
                except LifecycleError as e:
                    print(f"  Curation refused: {e}")

        if action.excuse_seats:
            print(f"  Excused: seats {action.excuse_seats}")
        if action.promote_chair_seat:
            print(f"  Chair promoted: seat {action.promote_chair_seat}")

        if not args.auto_curate:
            choice = input("\n[continue/wrap/summary] > ").strip().lower()
            if choice == "wrap":
                manager.wrap_session(session)
                print("Session wrapped.")
                break
            elif choice == "summary":
                manager.request_summary(session)
                print("Marked for summary. Minutes written — write the "
                      "summary yourself; no chair model is called (BL-018).")
                break

    wrote_on_exit = session.status != SessionStatus.ACTIVE
    if session.status == SessionStatus.ACTIVE and session.at_round_cap:
        print(f"\nRound cap ({session.max_rounds}) reached. Session auto-wrapped.")
        manager.wrap_session(session)
        wrote_on_exit = True

    # BL-026: wrap/summary already wrote the record; only write here if the
    # loop exited with the session still active (interrupted run).
    _write_and_report_artifacts(manager, session, already_written=wrote_on_exit)

    print(f"\nSession {session.id} complete. Status: {session.status.value}")
    print(f"Rounds completed: {session.current_round_number}")


async def _cmd_demo(args, config, store: SessionStore) -> None:
    announce_example_config(config)
    config.provider_mode = "mock"
    config.max_rounds = args.rounds

    manager = RoundManager(
        config, store,
        stenographer=Stenographer(config.artifacts_dir),
        resource_logger=ResourceLogger(config.resource_log_dir),
    )
    session = manager.create_session(prompt=args.prompt)

    sep = "=" * 60
    print(f"\n{sep}")
    print(f"DEMO SESSION {session.id} ({args.rounds} rounds, mock providers)")
    print(f"Experts: {[e.alias for e in session.active_experts]}")
    print(f"{sep}\n")

    for i in range(args.rounds):
        round_number = session.current_round_number + 1
        rsep = "=" * 40
        print(f"\n{rsep} ROUND {round_number} {rsep}")

        try:
            rnd = await manager.run_round(session)
        except RoundCapReached as e:
            print(f"\n{e}")
            break

        for take in rnd.takes:
            label = take.anonymous_label if session.anonymity else session.answer_label(take.seat)
            print(f"\n[{label}]:")
            print(take.content)

        action = default_curation(round_number)
        # Representative curation so the recorded artifact set exercises the
        # full D18 control surface (comment, excuse, promote-to-chair).
        if round_number == 2 and len(session.active_experts) > 2:
            action.comment = "Good diversity. Converge on schema design."
            action.excuse_seats = [session.active_experts[-1].seat]
        if round_number == 3 and not session.chair_seat:
            action.promote_chair_seat = session.active_experts[0].seat
        manager.curate(session, action)

    manager.wrap_session(session)
    # wrap_session already wrote the record — BL-026: don't write it twice.
    _write_and_report_artifacts(manager, session, already_written=True)
    print(f"\n{sep}")
    print(f"DEMO COMPLETE - {session.current_round_number} rounds, status: {session.status.value}")
    print(f"{sep}")


def _write_and_report_artifacts(manager: RoundManager, session, already_written: bool = False) -> None:
    """Write the stenographer record and print the file paths (Phase 3).

    BL-026: wrap_session/request_summary already write the record, so calling
    this straight afterwards rendered and wrote all four documents a second
    time. Pass already_written=True to just report the paths.
    """
    if already_written:
        from conference_engine.stenographer import artifact_stem
        if manager.stenographer:
            stem = artifact_stem(session, manager.stenographer.machine)
            written = {
                "transcript": manager.stenographer.artifacts_dir / f"{stem}.md",
                "minutes": manager.stenographer.artifacts_dir / f"{stem}-minutes.md",
                "decisions": manager.stenographer.artifacts_dir / f"{stem}-decisions.md",
                "attribution": manager.stenographer.artifacts_dir / f"{stem}-attribution.md",
            }
        else:
            written = {}
    else:
        written = manager.write_artifacts(session)
    if written:
        print("\n  Stenographer record written (commit is a human action):")
        for name, path in written.items():
            print(f"    {name:11s} {path}")


def _cmd_steno(args, config, store: SessionStore) -> None:
    """Regenerate the markdown record for a stored session."""
    session = store.load(args.session_id)
    if session is None:
        print(f"Session {args.session_id!r} not found.", file=sys.stderr)
        sys.exit(1)
    steno = Stenographer(config.artifacts_dir)
    written = steno.write(session)
    print(f"Wrote {len(written)} artifacts for session {session.id}:")
    for name, path in written.items():
        print(f"  {name:11s} {path}")


def _interactive_curation(session, round_number: int) -> CurationAction:
    print(f"\n--- CURATION (Round {round_number}) ---")
    print("Enter JSON or shortcuts:")
    print("  all = keep all | exclude 2 = exclude seat 2")
    print("  excuse 3 = excuse seat 3 | chair 1 = promote seat 1")

    raw = input("curation> ").strip()

    if not raw or raw.lower() == "all":
        return default_curation(round_number)

    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            return CurationAction(
                round_number=round_number,
                keep_seats=data.get("keep_seats", []),
                exclude_seats=data.get("exclude_seats", []),
                excuse_seats=data.get("excuse_seats", []),
                comment=data.get("comment", ""),
                promote_chair_seat=data.get("promote_chair_seat"),
            )
        except json.JSONDecodeError:
            print("  Invalid JSON - keeping all.")
            return default_curation(round_number)

    action = default_curation(round_number)
    parts = raw.split()
    i = 0
    while i < len(parts):
        cmd = parts[i].lower()
        if cmd == "exclude" and i + 1 < len(parts):
            action.exclude_seats.append(int(parts[i + 1]))
            i += 2
        elif cmd == "excuse" and i + 1 < len(parts):
            action.excuse_seats.append(int(parts[i + 1]))
            i += 2
        elif cmd == "chair" and i + 1 < len(parts):
            action.promote_chair_seat = int(parts[i + 1])
            i += 2
        elif cmd == "comment" and i + 1 < len(parts):
            action.comment = " ".join(parts[i + 1:])
            break
        else:
            i += 1
    return action


def _is_loopback_host(host: str) -> bool:
    """True only for names that stay on this machine.

    ``0`` is not loopback. On the deploy host it resolves to ``0.0.0.0`` and
    listens on every interface, same as an unspecified bind.
    """
    h = (host or "").strip().lower()
    return h in {"127.0.0.1", "localhost", "::1"}


def _is_unspecified_bind(host: str) -> bool:
    h = (host or "").strip().lower()
    return h in {"0.0.0.0", "::", "", "*"}


def _is_tailscale_cg_nat(ip: str) -> bool:
    """True for the carrier-grade NAT block some overlay networks use."""
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return a == 100 and 64 <= b <= 127


def discover_lan_ipv4s() -> list[str]:
    """Return candidate IPv4 addresses for phone handoff (stdlib only).

    Prefers a primary outbound interface IP, then other non-loopback IPv4s.
    Overlay addresses in that carrier-grade NAT block are included when present.
    """
    import socket

    found: list[str] = []
    # Primary route trick: UDP connect does not send packets
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                found.append(ip)
    except OSError:
        pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in found:
                found.append(ip)
    except OSError:
        pass

    return found


def pick_auth_display_urls(host: str, port: int, code: str) -> list[tuple[str, str]]:
    """Build labeled auth URLs for phone handoff. Never uses 0.0.0.0 as openable host.

    ``code`` is a one-time sign-in code. The access token is not placed in the URL.
    """
    labeled: list[tuple[str, str]] = []
    if _is_unspecified_bind(host):
        ips = discover_lan_ipv4s()
        tailscale = [ip for ip in ips if _is_tailscale_cg_nat(ip)]
        others = [ip for ip in ips if not _is_tailscale_cg_nat(ip)]
        for ip in tailscale:
            labeled.append(("Tailscale", f"http://{ip}:{port}/?code={code}"))
        for ip in others:
            labeled.append(("LAN", f"http://{ip}:{port}/?code={code}"))
        if not labeled:
            labeled.append(("Localhost (fallback)", f"http://127.0.0.1:{port}/?code={code}"))
    else:
        label = "Local" if _is_loopback_host(host) else "Bind"
        labeled.append((label, f"http://{host}:{port}/?code={code}"))
    return labeled


def print_terminal_qr(url: str) -> bool:
    """Print ASCII QR of url. Returns True if printed. Optional pure-Python qrcode."""
    try:
        import qrcode  # type: ignore
    except ImportError:
        return False
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    # print_ascii works without pillow
    qr.print_ascii(invert=True)
    return True


def _configured_base_urls(config) -> list[str]:
    """http(s) base URLs from config, without a trailing slash."""
    found: list[str] = []
    for raw in config.base_urls or []:
        text = str(raw).strip().rstrip("/")
        parsed = urlparse(text)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            found.append(text)
    return found


def _auth_db_path(args, config) -> str:
    """Same SQLite file the web process opens, unless --db names another."""
    requested = getattr(args, "db", None) or ""
    if requested and requested != "sessions/conference.db":
        return requested
    return str(Path(config.sessions_dir) / "conference.db")


def _cmd_unlock_link(args, config) -> None:
    """Print one unlock URL per configured base URL. The log line has no code."""
    from conference_engine.web.app import UNLOCK_TTL_MAX_S, mint_unlock_link

    ttl = int(args.ttl)
    if ttl < 1 or ttl > UNLOCK_TTL_MAX_S:
        print(
            f"ERROR: --ttl must be from 1 to {UNLOCK_TTL_MAX_S} seconds.",
            file=sys.stderr,
        )
        sys.exit(2)
    bases = _configured_base_urls(config)
    if not bases:
        print(
            "No base URLs configured. Set server.base_urls in config.yaml "
            "or CONFERENCE_BASE_URLS.",
            file=sys.stderr,
        )
        sys.exit(2)
    store = SessionStore(_auth_db_path(args, config))
    try:
        code = mint_unlock_link(store, ttl)
    finally:
        store.close()
    for base in bases:
        print(f"{base}/?code={code}")


def _cmd_serve(args, config) -> None:
    """Launch the FastAPI web UI via uvicorn."""
    announce_example_config(config)
    import uvicorn
    from conference_engine.web.app import create_app

    host = args.host or config.host
    port = args.port or config.port

    # Refuse a default or short token on any non-loopback bind (0.0.0.0 counts).
    if access_token_is_weak(config.auth_token):
        if _is_loopback_host(host):
            print(
                "WARNING: access token is the default or shorter than 24 characters "
                "(ok on localhost only). Set CONFERENCE_AUTH_TOKEN to a long secret "
                "before a LAN or Tailscale bind.",
                file=sys.stderr,
            )
        else:
            print(
                "ERROR: refusing to listen on a non-loopback address while the access "
                "token is the default or shorter than 24 characters "
                f"({host!r}).\n"
                "  Set a long token before exposing the UI on home Wi-Fi or Tailscale:\n"
                "    set CONFERENCE_AUTH_TOKEN=your-long-secret   "
                "(PowerShell: $env:CONFERENCE_AUTH_TOKEN=...)\n"
                "  Or bind only to localhost (default) for local-only smoke tests.",
                file=sys.stderr,
            )
            sys.exit(2)

    app = create_app(config)
    tls_on = bool(config.tls_certfile and config.tls_keyfile)
    scheme = "https" if tls_on else "http"
    code = app.state.auth_gate.mint_code()
    urls = pick_auth_display_urls(host, port, code)
    if tls_on:
        urls = [(label, url.replace("http://", "https://", 1)) for label, url in urls]
    primary_url = urls[0][1]

    print(f"\n  Conference Engine — phone-first UI")
    print(f"  Bind:    {host}:{port} ({scheme})")
    for label, url in urls:
        print(f"  Auth ({label}): {url}")
    print("  (Open an Auth URL on your phone — or scan the QR — to set the session cookie)")
    if print_terminal_qr(primary_url):
        print("  (QR encodes the first Auth URL above)")
    else:
        print("  (Install optional 'qrcode' for terminal QR: pip install qrcode)")
    print()
    # Uvicorn's proxy middleware trusts loopback and FORWARDED_ALLOW_IPS on
    # its own. Leave it off so only server.trusted_proxies can honour
    # X-Forwarded-Proto, X-Forwarded-Host, and X-Forwarded-For.
    if tls_on:
        uvicorn.run(
            app, host=host, port=port, reload=args.reload,
            proxy_headers=False,
            ssl_certfile=config.tls_certfile, ssl_keyfile=config.tls_keyfile,
        )
    else:
        uvicorn.run(
            app, host=host, port=port, reload=args.reload,
            proxy_headers=False,
        )


if __name__ == "__main__":
    main()
