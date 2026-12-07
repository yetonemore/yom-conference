"""Front-door gateway helpers: path prefix and owner assertion.

A fronting gateway on loopback may send ``X-Forwarded-Prefix`` and
``X-YOM-Owner-Assertion``. Conference honours them only from a trusted peer
and only when ``CONFERENCE_GATEWAY_ASSERTION_SECRET`` is set. Standalone
(no secret, no headers) is unchanged. See ``docs/GATEWAY-SERVICE-CONTRACT.md``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from starlette.requests import Request

ASSERTION_HEADER = "x-yom-owner-assertion"
PREFIX_HEADER = "x-forwarded-prefix"
ASSERTION_VERSION = "v1"
DEFAULT_AUD = "conference"
MAX_TTL_S = 60
CLOCK_SKEW_S = 30

# One path segment list: /s/conference. No scheme, no "..", no empty bits.
_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)+$")


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def join_prefix(prefix: str, path: str) -> str:
    """Join a public prefix onto an app-absolute path. Empty prefix is identity."""
    if not path.startswith("/"):
        path = "/" + path
    if not prefix:
        return path
    return prefix.rstrip("/") + path


def path_with_prefix(request: Request, path: str) -> str:
    prefix = getattr(getattr(request, "state", None), "url_prefix", "") or ""
    return join_prefix(prefix, path)


def gateway_feature_enabled(secret: str | None) -> bool:
    return bool(secret and secret.strip())


def normalize_prefix(raw: str) -> str | None:
    """Return a clean prefix or None when the value is unsafe / empty."""
    value = (raw or "").strip()
    if not value:
        return None
    if "://" in value or "\\" in value or ".." in value:
        return None
    if not value.startswith("/"):
        return None
    value = value.rstrip("/")
    if not value or not _PREFIX_RE.match(value):
        return None
    return value


def resolve_url_prefix(
    request: Request,
    *,
    trusted: set[str],
    secret: str | None,
) -> str:
    """Prefix for generated URLs. Empty unless trusted peer + feature + header."""
    if not gateway_feature_enabled(secret):
        return ""
    client = request.client
    host = client.host if client and client.host else ""
    if host not in trusted:
        return ""
    return normalize_prefix(request.headers.get(PREFIX_HEADER, "")) or ""


@dataclass(frozen=True)
class OwnerAssertion:
    sub: str
    iat: int
    exp: int
    aud: str
    nonce: str


class NonceCache:
    """Remember assertion nonces until their expiry (+ skew). Process-local."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}

    def _purge(self, now: float) -> None:
        # Keep the nonce through the exact instant `until` (exp + skew).
        # Purging on `until <= now` would forget it and accept a replay then.
        dead = [key for key, until in self._seen.items() if until < now]
        for key in dead:
            del self._seen[key]

    def seen(self, nonce: str, now: float) -> bool:
        self._purge(now)
        return nonce in self._seen

    def remember(self, nonce: str, until: float) -> None:
        self._seen[nonce] = until


def mint_owner_assertion(
    *,
    secret: str,
    sub: str,
    aud: str = DEFAULT_AUD,
    ttl_s: int = MAX_TTL_S,
    now: float | None = None,
    nonce: str | None = None,
) -> str:
    """Build a compact ``v1.<payload>.<sig>`` assertion (Gateway side / tests)."""
    if ttl_s < 1 or ttl_s > MAX_TTL_S:
        raise ValueError(f"ttl_s must be 1..{MAX_TTL_S}")
    stamped = int(time.time() if now is None else now)
    claims = {
        "sub": sub,
        "iat": stamped,
        "exp": stamped + int(ttl_s),
        "aud": aud,
        "nonce": nonce or secrets.token_urlsafe(12),
    }
    # Key order is part of the contract for the documented test vector.
    payload = json.dumps(claims, separators=(",", ":"), sort_keys=False).encode("utf-8")
    payload_b64 = b64url_encode(payload)
    signing_input = f"{ASSERTION_VERSION}.{payload_b64}"
    sig = b64url_encode(
        hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    )
    return f"{signing_input}.{sig}"


def verify_owner_assertion(
    token: str,
    *,
    secret: str,
    aud: str = DEFAULT_AUD,
    now: float | None = None,
    nonces: NonceCache | None = None,
) -> OwnerAssertion | None:
    """Constant-time verify. None on any failure (including replay)."""
    if not token or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    version, payload_b64, sig_b64 = parts
    if version != ASSERTION_VERSION or not payload_b64 or not sig_b64:
        return None
    # Non-ASCII or other garbage in the header must fail closed (no 500).
    try:
        signing_input = f"{version}.{payload_b64}".encode("ascii")
        got = b64url_decode(sig_b64)
    except (UnicodeError, ValueError, TypeError):
        return None
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if len(got) != len(expected) or not hmac.compare_digest(got, expected):
        return None
    try:
        claims: Any = json.loads(b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    sub = claims.get("sub")
    nonce = claims.get("nonce")
    aud_claim = claims.get("aud")
    # JSON integers only. Strings, floats, and bools are rejected.
    iat = claims.get("iat")
    exp = claims.get("exp")
    if type(iat) is not int or type(exp) is not int:
        return None
    if not isinstance(sub, str) or not sub.strip():
        return None
    if not isinstance(nonce, str) or not nonce.strip():
        return None
    if aud_claim != aud:
        return None
    if exp < iat or (exp - iat) > MAX_TTL_S:
        return None
    stamped = time.time() if now is None else float(now)
    if stamped + CLOCK_SKEW_S < iat:
        return None
    if stamped - CLOCK_SKEW_S > exp:
        return None
    if nonces is not None:
        if nonces.seen(nonce, stamped):
            return None
        nonces.remember(nonce, float(exp) + CLOCK_SKEW_S)
    return OwnerAssertion(sub=sub, iat=iat, exp=exp, aud=str(aud_claim), nonce=nonce)


def origin_matches_gateway(origin: str, public_origin: str) -> bool:
    """True when Origin equals the configured gateway public origin."""
    if not origin or not public_origin:
        return False
    left = urlparse(origin)
    right = urlparse(public_origin)
    if left.scheme not in {"http", "https"} or right.scheme not in {"http", "https"}:
        return False
    return (
        left.scheme == right.scheme
        and left.netloc.lower() == right.netloc.lower()
    )


# Documented test vector (also asserted in tests/test_gateway_front.py).
TEST_VECTOR_SECRET = "test-assertion-secret-0123456789ab"
TEST_VECTOR_PAYLOAD = (
    '{"sub":"owner@example.com","iat":1700000000,"exp":1700000060,'
    '"aud":"conference","nonce":"nOnceValue0001"}'
)
TEST_VECTOR_TOKEN = (
    "v1.eyJzdWIiOiJvd25lckBleGFtcGxlLmNvbSIsImlhdCI6MTcwMDAwMDAwMCwiZXhwIjox"
    "NzAwMDAwMDYwLCJhdWQiOiJjb25mZXJlbmNlIiwibm9uY2UiOiJuT25jZVZhbHVlMDAwMSJ9"
    ".xtm8OjPW2IQKEq32LcezZRTE-9itUq8rCZ16XbhD53o"
)
