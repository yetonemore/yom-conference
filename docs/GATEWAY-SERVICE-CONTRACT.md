# Gateway ↔ service contract (front door)

**Developer Preview.** Contract for running this service behind a fronting gateway. The gateway is the single sign-in door. Services stay
reachable on their own URL without the gateway. One gateway login grants
access to every hooked service; the service does not show a second unlock
form when the gateway already authenticated the owner.

This document is the wire contract. Conference implements the service side.
A gateway implements the front-door side independently from the test vector
below.

## Topology

```
browser  →  https://gateway.example/s/conference/...
gateway  →  http://127.0.0.1:<service-port>/...   (prefix stripped)
```

- Upstream must be loopback. The browser never chooses the upstream URL.
- The gateway strips the public prefix before the upstream request.
- The gateway does **not** forward the browser `Cookie`, `Authorization`, or
  `CF-*` headers to the service.
- The gateway strips `Set-Cookie` on the way out so a service session cookie
  never lands on the gateway origin.

## Request headers the gateway sends

| Header | Example | Required |
|---|---|---|
| `X-Forwarded-Prefix` | `/s/conference` | yes, when proxying under a sub-path |
| `X-Forwarded-Host` | `gateway.example.com` | yes |
| `X-Forwarded-Proto` | `https` | yes |
| `X-YOM-Owner-Assertion` | `v1.<payload>.<sig>` (see below) | yes when `auth: gateway-assertion` |
| `X-Forwarded-For` | client address | optional |

`X-Forwarded-Prefix` and `X-YOM-Owner-Assertion` are honoured **only** when the TCP
peer is in the trusted-proxy list (default: loopback only) **and** the
shared assertion secret is present. Ordinary `X-Forwarded-Proto`,
`X-Forwarded-Host`, and `X-Forwarded-For` work for trusted peers even without
that secret, so a standalone TLS proxy still works. These headers are ignored
from untrusted peers.

### Prefix rules

- Value is a path prefix the browser sees, e.g. `/s/conference`.
- Must start with `/`, must not contain `..`, a scheme, or `\`.
- Trailing `/` is ignored when joining (`/s/conference` + `/static/x` →
  `/s/conference/static/x`).
- Absent / invalid / untrusted → the service generates root-absolute URLs
  (`/static/...`, `/sessions/...`) exactly as in standalone mode.
- There is **no** process-wide `root_path`. Standalone on `/` keeps working.

What the service rewrites when the prefix applies: template links, static
asset URLs in HTML, HTMX `hx-*` targets, form `action`, unlock-page URLs,
`Location` redirects, and the `cc_session` cookie `Path`.

## Owner assertion (`X-YOM-Owner-Assertion`)

Purpose: prove to the service that the gateway has already authenticated the
suite owner, without exposing the service's own long-lived access token to
the gateway process beyond a dedicated shared secret, and without putting
that token or a service session cookie on the phone.

### Shared secret

- Service env (Conference): `CONFERENCE_GATEWAY_ASSERTION_SECRET`
- Gateway env: a matching secret for that service (name chosen by the
  gateway). **Not** the service unlock token.

### Compact token format

```
v1.<payload_b64url>.<sig_b64url>
```

1. **Payload** — UTF-8 JSON object, compact separators (no spaces), keys in
   this order: `sub`, `iat`, `exp`, `aud`, `nonce`.

   | Field | Type | Rule |
   |---|---|---|
   | `sub` | string | Owner id or email (non-empty) |
   | `iat` | integer | Unix seconds issued-at |
   | `exp` | integer | Unix seconds expiry; `exp - iat` must be `1..60` |
   | `aud` | string | Service audience; Conference expects `conference` |
   | `nonce` | string | Single-use opaque string (non-empty) |

2. **payload_b64url** — base64url of the payload bytes, **no padding**.

3. **Signing input** — the ASCII string `v1.` + `payload_b64url`.

4. **sig_b64url** — base64url (no padding) of
   `HMAC-SHA256(secret_utf8, signing_input_ascii)`.

### Service verification

From a trusted peer, with the secret configured:

1. Split on `.` into exactly three parts; version must be `v1`.
2. Recompute HMAC over `v1.<payload_b64url>`; compare with
   `hmac.compare_digest` (constant time). The verifier checks the signature
   over the exact transmitted bytes (spacing and key order do not matter as
   long as the signer signs what it sends).
3. JSON-decode the payload; check `aud`, `sub`, `nonce`, `iat`/`exp` bounds.
4. Accept clock skew of ±30 seconds (`now` in `[iat - 30, exp + 30]`).
5. Reject a nonce already seen; remember it until `exp + 30`. The gateway
   therefore mints a **fresh** assertion (new nonce) on every upstream
   request; replaying one header value fails assertion authentication in that process.
   A valid standalone cookie may still authenticate the request.
6. On success: treat the request as an authenticated owner **without**
   setting or requiring `cc_session`, and without reading the service unlock
   token. Same-origin checks also accept the configured gateway public
   origin (e.g. `CONFERENCE_GATEWAY_PUBLIC_ORIGIN=https://gateway.example.com`)
   for that request.

Invalid, expired, wrong-aud, bad-signature, replayed, or untrusted assertions
do not authenticate. A valid standalone `cc_session` cookie can still grant
access; otherwise the unlock page is shown. `/health` and `/static/*` stay open.

### Preview verifier limits

The minting contract above requires `1..60` seconds. This preview verifier
also accepts a correctly signed zero-second lifetime and applies the same
±30-second skew. Its nonce cache is process-local: restart or another worker
can accept an otherwise valid assertion again. Use one service worker;
persistent replay prevention is not implemented.

The configured gateway Origin is accepted from a trusted peer when the secret
is set, before assertion or cookie authentication. Origin acceptance alone
does not authenticate a request.

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference) · [Security](../SECURITY.md)

## Test vector

Use this exact vector to implement the gateway mint independently.

| Item | Value |
|---|---|
| Secret (UTF-8) | `test-assertion-secret-0123456789ab` |
| Payload JSON | `{"sub":"owner@example.com","iat":1700000000,"exp":1700000060,"aud":"conference","nonce":"nOnceValue0001"}` |
| `payload_b64url` | `eyJzdWIiOiJvd25lckBleGFtcGxlLmNvbSIsImlhdCI6MTcwMDAwMDAwMCwiZXhwIjoxNzAwMDAwMDYwLCJhdWQiOiJjb25mZXJlbmNlIiwibm9uY2UiOiJuT25jZVZhbHVlMDAwMSJ9` |
| `sig_b64url` | `xtm8OjPW2IQKEq32LcezZRTE-9itUq8rCZ16XbhD53o` |
| Full header value | `v1.eyJzdWIiOiJvd25lckBleGFtcGxlLmNvbSIsImlhdCI6MTcwMDAwMDAwMCwiZXhwIjoxNzAwMDAwMDYwLCJhdWQiOiJjb25mZXJlbmNlIiwibm9uY2UiOiJuT25jZVZhbHVlMDAwMSJ9.xtm8OjPW2IQKEq32LcezZRTE-9itUq8rCZ16XbhD53o` |

Verify at `now = 1700000030` (inside the window). A second verify with the
same nonce must fail (replay).

## Conference env (service side)

| Variable | Role |
|---|---|
| `CONFERENCE_GATEWAY_ASSERTION_SECRET` | Enables the gateway feature; HMAC key |
| `CONFERENCE_GATEWAY_PUBLIC_ORIGIN` | Optional. e.g. `https://gateway.example.com`. Accepted as Origin when the peer is trusted and the feature is on |
| `CONFERENCE_TRUSTED_PROXIES` / `server.trusted_proxies` | Who may assert forwarded headers (default loopback) |

Unset secret → ignore prefix and assertion headers entirely (standalone).
