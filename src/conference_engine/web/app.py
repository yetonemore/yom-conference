"""FastAPI application factory for the Conference engine web UI.

Phone-first, server-rendered with HTMX. No heavy JS frameworks.
Sign-in is a POST. The cookie is a random server-side session id.
A QR link carries a one-time code, never the access token.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from conference_engine.config import EngineConfig, load_config
from conference_engine.gateway import GatewayClient, GatewayURLError
from conference_engine.notify import TelegramNudge
from conference_engine.resource_log import ResourceLogger
from conference_engine.round_manager import RoundManager
from conference_engine.round_runner import RoundSupervisor, recover_on_startup
from conference_engine.session_store import SessionLocks, SessionStore
from conference_engine.stenographer import Stenographer
from conference_engine.web.gateway_front import (
    ASSERTION_HEADER,
    NonceCache,
    gateway_feature_enabled,
    join_prefix,
    origin_matches_gateway,
    path_with_prefix,
    resolve_url_prefix,
    verify_owner_assertion,
)

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

COOKIE_NAME = "cc_session"
CODE_TTL_S = 60
UNLOCK_TTL_DEFAULT_S = 600
UNLOCK_TTL_MAX_S = 900
SESSION_MAX_AGE_S = 86400 * 7

log = logging.getLogger("conference_engine.auth")

_SECRET_IN_LOG = re.compile(r"(?i)(code|token)=([^&\s\"']+)")


def _redact_secret(value: str) -> str:
    return _SECRET_IN_LOG.sub(r"\1=[redacted]", value)


class _SecretRedactingFilter(logging.Filter):
    """Drop query secrets if a request line is ever logged.

    uvicorn's AccessFormatter unpacks record.args as
    (client, method, path, http_version, status). Redact the path string
    inside that tuple. Never replace args with an empty tuple: that makes
    every ?code= / ?token= access line raise ValueError instead of logging.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and args:
            record.args = tuple(
                _redact_secret(item) if isinstance(item, str) else item
                for item in args
            )
        elif isinstance(args, dict) and args:
            record.args = {
                key: _redact_secret(item) if isinstance(item, str) else item
                for key, item in args.items()
            }
        # A fully rendered line (no %-args) carries the secret in msg.
        # A format string is redacted too, but its % placeholders do not match.
        if isinstance(record.msg, str):
            record.msg = _redact_secret(record.msg)
        return True


def _install_secret_log_filter() -> None:
    redactor = _SecretRedactingFilter()
    for name in ("conference_engine.auth", "uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, _SecretRedactingFilter) for item in logger.filters):
            logger.addFilter(redactor)


_install_secret_log_filter()


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _expiry_stamp(expires_at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at))


def _token_form(code: str = "", prefix: str = "") -> str:
    hidden = ""
    if code:
        hidden = f'<input type="hidden" name="code" value="{_html(code)}">'
    css_schemes = join_prefix(prefix, "/static/yom-ds/schemes.css")
    css_kit = join_prefix(prefix, "/static/yom-ds/yom-ds.css")
    boot = join_prefix(prefix, "/static/yom-ds/boot.js")
    css_tool = join_prefix(prefix, "/static/style.css")
    unlock = join_prefix(prefix, "/unlock")
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Conference — Access</title>
  <!-- YOM design system kit: style.css owns no palette, so this page needs the
       scheme tokens as well. Same order as base.html. -->
  <link rel="stylesheet" href="{css_schemes}">
  <link rel="stylesheet" href="{css_kit}">
  <script src="{boot}"></script>
  <link rel="stylesheet" href="{css_tool}">
</head>
<body style="display:flex;align-items:center;justify-content:center;min-height:100dvh">
  <div class="card" style="width:100%;max-width:20rem;text-align:center">
    <h1 style="font-size:1.2rem">Conference Engine</h1>
    <p class="meta" style="margin-bottom:var(--pad)">Enter access token</p>
    <form method="post" action="{unlock}">
      <label for="token" style="text-align:left">Access token</label>
      <input type="password" id="token" name="token" placeholder="Token"
        autofocus autocomplete="off" style="text-align:center">
      {hidden}
      <button type="submit">Unlock</button>
    </form>
  </div>
</body>
</html>
"""


# Same page with no code / no prefix. The kit pin checks this string for the stylesheets.
_TOKEN_FORM = _token_form()


def _gate_page(inner: str, prefix: str = "") -> str:
    css_schemes = join_prefix(prefix, "/static/yom-ds/schemes.css")
    css_kit = join_prefix(prefix, "/static/yom-ds/yom-ds.css")
    boot = join_prefix(prefix, "/static/yom-ds/boot.js")
    css_tool = join_prefix(prefix, "/static/style.css")
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Conference — Access</title>
  <link rel="stylesheet" href="{css_schemes}">
  <link rel="stylesheet" href="{css_kit}">
  <script src="{boot}"></script>
  <link rel="stylesheet" href="{css_tool}">
</head>
<body style="display:flex;align-items:center;justify-content:center;min-height:100dvh">
  <div class="card" style="width:100%;max-width:20rem;text-align:center">
    {inner}
  </div>
</body>
</html>
"""


def _unlock_button_page(code: str, prefix: str = "") -> str:
    """One tap. The code is posted; opening the page does not spend it."""
    hidden = f'<input type="hidden" name="code" value="{_html(code)}">'
    unlock = join_prefix(prefix, "/unlock")
    return _gate_page(f"""
    <h1 style="font-size:1.2rem">Conference</h1>
    <p class="meta" style="margin-bottom:var(--pad)">Unlock this phone</p>
    <form method="post" action="{unlock}">
      {hidden}
      <button type="submit">Unlock this device</button>
    </form>
    """, prefix=prefix)


def _plain_page(message: str, prefix: str = "") -> str:
    return _gate_page(f"""
    <h1 style="font-size:1.2rem">Conference</h1>
    <p>{_html(message)}</p>
    """, prefix=prefix)

def _html(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


class AuthGate:
    """Hashed sessions and unlock codes in SQLite. The raw token is never a cookie."""

    def __init__(
        self,
        auth_token: str,
        store,
        trusted_proxies: list[str] | None = None,
        session_ttl_s: int = SESSION_MAX_AGE_S,
        gateway_assertion_secret: str = "",
        gateway_public_origin: str = "",
    ):
        self._token_hash = hashlib.sha256(auth_token.encode()).digest()
        self._store = store
        self.trusted_proxies = {
            item.strip() for item in (trusted_proxies or []) if item and item.strip()
        }
        self.session_ttl_s = int(session_ttl_s) if session_ttl_s and session_ttl_s > 0 else SESSION_MAX_AGE_S
        self.gateway_assertion_secret = (gateway_assertion_secret or "").strip()
        self.gateway_public_origin = (gateway_public_origin or "").strip().rstrip("/")
        self.assertion_nonces = NonceCache()
        self.attempt_limit = 10
        self.attempt_window_s = 60.0
        self._attempts: dict[str, list[float]] = {}
        self._now = time.time

    def token_matches(self, token: str) -> bool:
        # BL-020: constant-time compare. `==` on digests leaks position of the
        # first differing byte through timing.
        if not token:
            return False
        candidate = hashlib.sha256(token.encode()).digest()
        return hmac.compare_digest(candidate, self._token_hash)

    def mint_code(self, ttl: float = CODE_TTL_S) -> str:
        """A single-use code. Only its hash is stored. The log line has no secret."""
        now = self._now()
        code = secrets.token_urlsafe(18 if ttl > CODE_TTL_S else 9)
        self._remember_code(code, now + ttl, now)
        return code

    def _remember_code(self, code: str, expires_at: float, now: float) -> None:
        self._store.put_unlock_code(hash_secret(code), expires_at, now)
        log.info("unlock link minted, expires %s", _expiry_stamp(expires_at))

    def code_status(self, code: str) -> str:
        if not code:
            return "missing"
        return self._store.unlock_code_status(hash_secret(code), self._now())

    def consume_code(self, code: str) -> bool:
        if not code:
            return False
        return self._store.consume_unlock_code(hash_secret(code), self._now())

    def allow_attempt(self, client_key: str) -> bool:
        """Rate-limit unlock POSTs and GET /?code= lookups.

        Both share one counter per client. A rejected attempt does not
        extend the window.
        """
        now = self._now()
        key = client_key or "unknown"
        recent = [
            stamp for stamp in self._attempts.get(key, [])
            if now - stamp < self.attempt_window_s
        ]
        if len(recent) >= self.attempt_limit:
            self._attempts[key] = recent
            return False
        recent.append(now)
        self._attempts[key] = recent
        return True

    def session_ok(self, session_id: str) -> bool:
        if not session_id:
            return False
        return self._store.auth_session_live(hash_secret(session_id), self._now())

    def open_session(self) -> str:
        session_id = secrets.token_urlsafe(32)
        now = self._now()
        self._store.put_auth_session(
            hash_secret(session_id), now + self.session_ttl_s, now
        )
        return session_id

    def secure_for(self, request: Request) -> bool:
        """Secure on a real HTTPS request, or when a trusted proxy says so.

        A phone on plain HTTP is not Secure. X-Forwarded-Proto from anyone
        else is ignored, so a LAN client cannot flip the flag.
        """
        if request.url.scheme == "https":
            return True
        if not _peer_is_trusted(request, self.trusted_proxies):
            return False
        forwarded = request.headers.get("x-forwarded-proto", "")
        return forwarded.split(",")[0].strip().lower() == "https"


def mint_unlock_link(store, ttl: float, now: float | None = None) -> str:
    """Mint one unlock code into the shared SQLite file. Returns the raw code."""
    _install_secret_log_filter()
    stamped = time.time() if now is None else now
    code = secrets.token_urlsafe(18)
    store.put_unlock_code(hash_secret(code), stamped + ttl, stamped)
    log.info("unlock link minted, expires %s", _expiry_stamp(stamped + ttl))
    return code


def _client_host(request: Request) -> str:
    client = request.client
    if client is None or not client.host:
        return ""
    return client.host


def _peer_is_trusted(request: Request, trusted: set[str]) -> bool:
    return _client_host(request) in trusted


def _forwarded_client(header: str) -> str:
    """First address in an X-Forwarded-For list. Empty when there is none."""
    for part in header.split(","):
        item = part.strip()
        if item:
            return item
    return ""


def _rate_limit_key(request: Request, trusted: set[str]) -> str:
    """Who the unlock counter belongs to.

    The real client is taken from X-Forwarded-For only when the TCP peer is a
    trusted proxy. A LAN client cannot pick a fresh bucket by forging that header.
    """
    if _peer_is_trusted(request, trusted):
        forwarded = _forwarded_client(request.headers.get("x-forwarded-for", ""))
        if forwarded:
            return forwarded
    return _client_host(request) or "unknown"


def _browser_host(request: Request, trusted: set[str]) -> str:
    """Host the browser used. A trusted proxy may pass it in X-Forwarded-Host."""
    if _peer_is_trusted(request, trusted):
        forwarded = request.headers.get("x-forwarded-host", "")
        host = forwarded.split(",")[0].strip()
        if host:
            return host
    return request.headers.get("host", "")


def _browser_scheme(request: Request, trusted: set[str]) -> str:
    if _peer_is_trusted(request, trusted):
        forwarded = request.headers.get("x-forwarded-proto", "")
        scheme = forwarded.split(",")[0].strip().lower()
        if scheme in {"http", "https"}:
            return scheme
    return request.url.scheme


def _same_origin(
    request: Request,
    trusted: set[str],
    *,
    gateway_public_origin: str = "",
    gateway_feature_on: bool = False,
) -> bool:
    """Absent Origin is allowed. A present Origin must be the one this request used.

    That is the LAN host on a direct request, or the tailnet / gateway host a
    trusted proxy forwards. A forwarded host from any other client is ignored.
    When the gateway feature is on and the peer is trusted, the configured
    gateway public origin is also accepted.
    """
    origin = request.headers.get("origin")
    if not origin:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = _browser_host(request, trusted)
    scheme = _browser_scheme(request, trusted)
    if bool(host) and parsed.netloc.lower() == host.lower() and parsed.scheme == scheme:
        return True
    if (
        gateway_feature_on
        and gateway_public_origin
        and _peer_is_trusted(request, trusted)
        and origin_matches_gateway(origin, gateway_public_origin)
    ):
        return True
    return False


def _request_prefix(request: Request) -> str:
    return getattr(request.state, "url_prefix", "") or ""


class UrlPrefixMiddleware(BaseHTTPMiddleware):
    """Stash X-Forwarded-Prefix on request.state when trusted + feature configured."""

    def __init__(self, app, gate: AuthGate):
        super().__init__(app)
        self.gate = gate

    async def dispatch(self, request: Request, call_next):
        request.state.url_prefix = resolve_url_prefix(
            request,
            trusted=self.gate.trusted_proxies,
            secret=self.gate.gateway_assertion_secret,
        )
        return await call_next(request)


class TokenAuthMiddleware(BaseHTTPMiddleware):
    """POST unlock. GET never redeems a token or a code.

    A valid gateway owner assertion from a trusted peer authenticates without
    a ``cc_session`` cookie and without exposing the unlock token.
    """

    def __init__(self, app, gate: AuthGate):
        super().__init__(app)
        self.gate = gate

    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith("/static") or request.url.path == "/health":
            return await call_next(request)

        feature_on = gateway_feature_enabled(self.gate.gateway_assertion_secret)
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _same_origin(
            request,
            self.gate.trusted_proxies,
            gateway_public_origin=self.gate.gateway_public_origin,
            gateway_feature_on=feature_on,
        ):
            return HTMLResponse("cross-origin refused", status_code=403)

        if request.method == "POST" and request.url.path == "/unlock":
            return await self._unlock(request)

        if self._assertion_ok(request):
            request.state.gateway_owner = True
            return await call_next(request)

        cookie = request.cookies.get(COOKIE_NAME, "")
        if self.gate.session_ok(cookie):
            return await call_next(request)

        prefix = _request_prefix(request)
        # A link may carry a one-time code. Showing the page does not spend it.
        # GET ?token= is ignored on purpose: the secret must not travel in a URL.
        # Looking the code up is rate-limited on the same counter as POST /unlock.
        code = request.query_params.get("code", "")
        if code:
            client_key = _rate_limit_key(request, self.gate.trusted_proxies)
            if not self.gate.allow_attempt(client_key):
                log.info("unlock refused")
                return HTMLResponse(
                    _plain_page(
                        "Too many unlock attempts. Wait a minute and try again.",
                        prefix=prefix,
                    ),
                    status_code=429,
                )
            return HTMLResponse(_code_page(self.gate, code, prefix=prefix), status_code=401)
        return HTMLResponse(_token_form(prefix=prefix), status_code=401)

    def _assertion_ok(self, request: Request) -> bool:
        secret = self.gate.gateway_assertion_secret
        if not gateway_feature_enabled(secret):
            return False
        if not _peer_is_trusted(request, self.gate.trusted_proxies):
            return False
        raw = request.headers.get(ASSERTION_HEADER, "")
        if not raw:
            return False
        claims = verify_owner_assertion(
            raw,
            secret=secret,
            nonces=self.gate.assertion_nonces,
            now=self.gate._now(),
        )
        if claims is None:
            return False
        request.state.gateway_owner_sub = claims.sub
        return True

    async def _unlock(self, request: Request) -> Response:
        form = await request.form()
        # The body is the only place a code is spent. A query string is not.
        token = str(form.get("token") or "")
        code = str(form.get("code") or "")
        prefix = _request_prefix(request)
        client_key = _rate_limit_key(request, self.gate.trusted_proxies)
        if not self.gate.allow_attempt(client_key):
            log.info("unlock refused")
            return HTMLResponse(
                _plain_page(
                    "Too many unlock attempts. Wait a minute and try again.",
                    prefix=prefix,
                ),
                status_code=429,
            )
        opened = False
        if token and self.gate.token_matches(token):
            opened = True
        elif code and self.gate.consume_code(code):
            opened = True
        if opened:
            session_id = self.gate.open_session()
            response = Response(status_code=303)
            response.headers["Location"] = path_with_prefix(request, "/")
            cookie_path = prefix if prefix else "/"
            response.set_cookie(
                COOKIE_NAME,
                session_id,
                httponly=True,
                samesite="lax",
                max_age=self.gate.session_ttl_s,
                secure=self.gate.secure_for(request),
                path=cookie_path,
            )
            return response
        log.info("unlock refused")
        if code:
            return HTMLResponse(_code_page(self.gate, code, prefix=prefix), status_code=401)
        return HTMLResponse(_token_form(prefix=prefix), status_code=401)


def _code_page(gate: AuthGate, code: str, prefix: str = "") -> str:
    """Button while the code is live. A plain sentence once it is spent or old."""
    status = gate.code_status(code)
    if status == "live":
        return _unlock_button_page(code, prefix=prefix)
    if status == "used":
        return _plain_page("This unlock link has already been used.", prefix=prefix)
    if status == "expired":
        return _plain_page("This unlock link has expired.", prefix=prefix)
    return _plain_page("This unlock link is not valid.", prefix=prefix)

class _PrefixedTemplates(Jinja2Templates):
    """Inject ``prefix`` and ``p`` into every template context.

    ``env.globals`` carries an identity ``p`` so unit tests that render a
    partial directly (no request) still resolve standalone paths.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.env.globals.setdefault("prefix", "")
        self.env.globals.setdefault("p", lambda path: join_prefix("", path))

    def TemplateResponse(self, request: Request, name: str, context: dict | None = None, **kwargs):
        ctx = dict(context or {})
        prefix = _request_prefix(request)
        ctx.setdefault("prefix", prefix)
        ctx.setdefault("p", lambda path, _prefix=prefix: join_prefix(_prefix, path))
        return super().TemplateResponse(request, name, context=ctx, **kwargs)


def _gateway_from_env(config: EngineConfig) -> GatewayClient | None:
    """Build a client only when the operator opted in and both env values exist.

    Construction does not dial the Gateway. An http URL that is not a test
    fake is refused here so a live session cannot start against cleartext.
    """
    if not config.gateway_opt_in:
        return None
    url = os.environ.get("CONFERENCE_GATEWAY_URL", "").strip()
    token = os.environ.get("CONFERENCE_GATEWAY_TOKEN", "").strip()
    if not url or not token:
        return None
    try:
        return GatewayClient(url, token)
    except GatewayURLError:
        return None


@asynccontextmanager
async def _lifespan(app: FastAPI):
    cfg = getattr(app.state, "config", None)
    await recover_on_startup(
        getattr(app.state, "store", None),
        getattr(app.state, "gateway", None),
        artifacts_dir=getattr(cfg, "artifacts_dir", None),
    )
    yield


def create_app(config: EngineConfig | None = None, skip_auth: bool = False) -> FastAPI:
    """Create and configure the FastAPI app.

    Args:
        config: Engine config. Loaded from disk if None.
        skip_auth: If True, skip token middleware (for tests).
    """
    if config is None:
        config = load_config()

    app = FastAPI(title="Conference Engine", version="0.2.0", lifespan=_lifespan)

    locks = SessionLocks()
    store = SessionStore(config.sessions_dir + "/conference.db", locks=locks)
    gate = AuthGate(
        config.auth_token,
        store,
        trusted_proxies=config.trusted_proxies,
        session_ttl_s=config.session_ttl_s,
        gateway_assertion_secret=config.gateway_assertion_secret,
        gateway_public_origin=config.gateway_public_origin,
    )
    app.state.auth_gate = gate
    # Starlette: last added = outermost. Prefix must wrap auth so unlock pages
    # see request.state.url_prefix. Prefix middleware stays on for skip_auth tests.
    if not skip_auth:
        app.add_middleware(TokenAuthMiddleware, gate=gate)
    app.add_middleware(UrlPrefixMiddleware, gate=gate)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    templates = _PrefixedTemplates(directory=str(TEMPLATES_DIR))
    from conference_engine.markdown_render import render_markdown_safe
    templates.env.filters["render_md"] = render_markdown_safe
    stenographer = Stenographer(config.artifacts_dir)
    resource_logger = ResourceLogger(config.resource_log_dir)
    manager = RoundManager(
        config, store, stenographer=stenographer, resource_logger=resource_logger,
        locks=locks,
    )
    nudge = TelegramNudge.from_env()
    if config.public_url and not nudge.public_url:
        nudge.public_url = config.public_url.rstrip("/")

    gateway = _gateway_from_env(config)
    supervisor = RoundSupervisor(manager, store, locks, gateway=gateway)

    app.state.config = config
    app.state.store = store
    app.state.locks = locks
    app.state.background_tasks = set()
    app.state.manager = manager
    app.state.stenographer = stenographer
    app.state.resource_logger = resource_logger
    app.state.nudge = nudge
    app.state.templates = templates
    app.state.gateway = gateway
    app.state.machines_payload = None
    app.state.supervisor = supervisor

    from conference_engine.templates_store import (
        seed_starter_templates,
        sync_templates_from_dir,
    )
    if not store.list_templates():
        seed_starter_templates(store)
    if config.templates_dir:
        try:
            sync_templates_from_dir(store, config.templates_dir)
        except OSError:
            log.warning("templates dir sync skipped (unreadable directory)")

    from conference_engine.web.routes import router
    app.include_router(router)

    return app
