"""Configuration loader — reads config.yaml and .env for the Conference engine."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from conference_engine.models import DEFAULT_LABEL_FORMAT, Expert, PacketFormat

log = logging.getLogger("conference_engine.config")

# A non-loopback bind is refused while the token is still this value, or
# shorter than MIN_ACCESS_TOKEN_LEN. Loopback may still warn and start.
DEFAULT_AUTH_TOKEN = "change-me"
MIN_ACCESS_TOKEN_LEN = 24
DEFAULT_SESSION_TTL_S = 7 * 24 * 60 * 60
DEFAULT_TRUSTED_PROXIES = ("127.0.0.1", "::1")


def access_token_is_weak(token: Optional[str]) -> bool:
    """True for the default token or any secret shorter than 24 characters.

    Surrounding whitespace does not count, so a padded short token is still weak.
    """
    value = (token or "").strip()
    return value == DEFAULT_AUTH_TOKEN or len(value) < MIN_ACCESS_TOKEN_LEN


@dataclass
class EngineConfig:
    anonymity_default: bool = True
    max_experts: int = 5
    typical_experts: int = 3
    max_rounds: int = 10
    packet_format: PacketFormat = PacketFormat.COMBINED
    verbatim_rounds: int = 2
    # BL-019: per-expert call deadline. One hung provider must not stall the
    # whole round. 0 or negative disables the bound.
    expert_timeout_s: float = 120.0
    panel: list[Expert] = field(default_factory=list)
    chair_seat: Optional[int] = None
    sessions_dir: str = "sessions"
    artifacts_dir: str = "logs/minutes"
    resource_log_dir: str = "logs/resources"
    # Slice B: optional folder of template files synced at startup (insert-only).
    templates_dir: str = "templates"
    provider_mode: str = "mock"
    auth_token: str = DEFAULT_AUTH_TOKEN
    host: str = "127.0.0.1"
    port: int = 8080
    # Ways a phone opens this app. `conference unlock-link` prints one URL each.
    base_urls: list[str] = field(default_factory=list)
    # Peers allowed to assert X-Forwarded-Proto, X-Forwarded-Host, and
    # X-Forwarded-For. A phone on the LAN is not in this list.
    trusted_proxies: list[str] = field(default_factory=lambda: list(DEFAULT_TRUSTED_PROXIES))
    # Browser sign-in lifetime. Stored in SQLite, so a restart does not end it.
    session_ttl_s: int = DEFAULT_SESSION_TTL_S
    public_url: str = ""
    tls_certfile: str = ""
    tls_keyfile: str = ""
    # True when config.yaml was absent and config.example.yaml was loaded.
    # A first run must be able to see that it is not using an operator file.
    loaded_example_config: bool = False
    # Gateway seats appear on the new-session screen only after the operator
    # sets this. The URL and token come from the environment, not from YAML.
    gateway_opt_in: bool = False
    # Shared HMAC secret for a fronting gateway's owner assertion. Empty =
    # standalone: ignore X-Forwarded-Prefix and X-YOM-Owner-Assertion.
    # See docs/GATEWAY-SERVICE-CONTRACT.md. Never the unlock token.
    gateway_assertion_secret: str = ""
    # Public origin of the fronting gateway (e.g. https://gateway.example.com).
    # Accepted as Origin when the peer is trusted and the assertion feature is on.
    gateway_public_origin: str = ""
    # Optional extra strip patterns. Empty means no extra prefix rules.
    identity_packs: list[str] = field(default_factory=list)
    # Default copied onto each new session. Overridable per session.
    label_format: str = DEFAULT_LABEL_FORMAT


def load_config(config_path: Optional[str] = None, env_path: Optional[str] = None) -> EngineConfig:
    """Load engine config from YAML file + .env overrides."""
    cfg = EngineConfig()

    if env_path:
        _load_dotenv(Path(env_path))
    else:
        _load_dotenv(Path(".env"))

    cfg.provider_mode = os.environ.get("CONFERENCE_PROVIDER_MODE", "mock")
    cfg.auth_token = os.environ.get("CONFERENCE_AUTH_TOKEN", DEFAULT_AUTH_TOKEN)
    # Phase 4: public base URL for the TG nudge link; TLS cert/key for direct HTTPS.
    cfg.public_url = os.environ.get("CONFERENCE_PUBLIC_URL", "")
    cfg.tls_certfile = os.environ.get("CONFERENCE_TLS_CERTFILE", "")
    cfg.tls_keyfile = os.environ.get("CONFERENCE_TLS_KEYFILE", "")
    cfg.gateway_assertion_secret = os.environ.get(
        "CONFERENCE_GATEWAY_ASSERTION_SECRET", ""
    ).strip()
    cfg.gateway_public_origin = os.environ.get(
        "CONFERENCE_GATEWAY_PUBLIC_ORIGIN", ""
    ).strip().rstrip("/")

    requested = Path(config_path) if config_path else Path("config.yaml")
    path = requested
    if not path.exists():
        example = Path("config.example.yaml")
        # Only the real fallback counts: the requested file is missing and the
        # example file is a different path that does exist (review S7).
        if example.exists() and example.resolve() != requested.resolve():
            log.warning(
                "config.yaml is absent (%s); loaded example config %s. "
                "Copy it to config.yaml before a real session.",
                requested,
                example,
            )
            cfg.loaded_example_config = True
            path = example
        else:
            _apply_listen_env(cfg)
            return cfg

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    session = raw.get("session", {})
    cfg.anonymity_default = session.get("anonymity_default", True)
    cfg.max_experts = session.get("max_experts", 5)
    cfg.typical_experts = session.get("typical_experts", 3)
    cfg.max_rounds = session.get("max_rounds", 10)
    fmt = session.get("packet_format", "combined")
    cfg.packet_format = PacketFormat.PER_TAKE if fmt == "per_take" else PacketFormat.COMBINED
    cfg.verbatim_rounds = session.get("verbatim_rounds", 2)
    cfg.expert_timeout_s = float(session.get("expert_timeout_s", 120.0))

    gateway = raw.get("gateway") or {}
    cfg.gateway_opt_in = bool(gateway.get("opt_in_accepted", False))

    anonymity = raw.get("anonymity") or {}
    packs = anonymity.get("identity_packs") or []
    cfg.identity_packs = [str(name) for name in packs if str(name).strip()]
    cfg.label_format = str(anonymity.get("label_format") or DEFAULT_LABEL_FORMAT)

    panel = raw.get("panel", [])
    cfg.panel = [
        Expert(
            seat=p.get("seat", i + 1),
            alias=p.get("alias", f"expert-{i + 1}"),
            model=p.get("model", "mock/default"),
            kind=p.get("kind", "model"),
            options=dict(p.get("options") or {}),
        )
        for i, p in enumerate(panel)
    ]

    chair = raw.get("chair", {})
    cfg.chair_seat = chair.get("seat") if chair else None

    paths = raw.get("paths", {})
    cfg.sessions_dir = paths.get("sessions_dir", "sessions")
    cfg.artifacts_dir = paths.get("artifacts_dir", "logs/minutes")
    cfg.resource_log_dir = paths.get("resource_log_dir", "logs/resources")
    cfg.templates_dir = paths.get("templates_dir", "templates")

    _apply_server_block(cfg, raw.get("server") or {})
    _apply_listen_env(cfg)
    return cfg


def _apply_server_block(cfg: EngineConfig, server: object) -> None:
    """Optional `server:` block. Environment variables override it afterwards."""
    if not isinstance(server, dict):
        return
    host = str(server.get("host") or "").strip()
    if host:
        cfg.host = host
    if server.get("port") is not None:
        cfg.port = int(server["port"])
    if "trusted_proxies" in server:
        cfg.trusted_proxies = [
            str(item).strip()
            for item in (server.get("trusted_proxies") or [])
            if str(item).strip()
        ]
    if "base_urls" in server:
        cfg.base_urls = [
            str(item).strip()
            for item in (server.get("base_urls") or [])
            if str(item).strip()
        ]
    if server.get("session_ttl_s") is not None:
        ttl = int(server["session_ttl_s"])
        if ttl > 0:
            cfg.session_ttl_s = ttl


def _apply_listen_env(cfg: EngineConfig) -> None:
    """Env wins over the YAML server block. Unset variables leave YAML alone."""
    host = os.environ.get("CONFERENCE_HOST", "").strip()
    if host:
        cfg.host = host
    port = os.environ.get("CONFERENCE_PORT", "").strip()
    if port:
        cfg.port = int(port)
    if "CONFERENCE_BASE_URLS" in os.environ:
        cfg.base_urls = [
            part.strip()
            for part in os.environ.get("CONFERENCE_BASE_URLS", "").split(",")
            if part.strip()
        ]
    if "CONFERENCE_TRUSTED_PROXIES" in os.environ:
        cfg.trusted_proxies = [
            part.strip()
            for part in os.environ.get("CONFERENCE_TRUSTED_PROXIES", "").split(",")
            if part.strip()
        ]
    ttl = os.environ.get("CONFERENCE_SESSION_TTL_S", "").strip()
    if ttl:
        parsed = int(ttl)
        if parsed > 0:
            cfg.session_ttl_s = parsed


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader — no external dependency."""
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = value
