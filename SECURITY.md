# Security

**Developer Preview.** Yet One More Conference Room is for operators who run their own models or their own Yet One More Relay. It is a single-operator room, not a multi-tenant service.

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference)

## Report a problem

Open a private security report on GitHub for [yetonemore/yom-conference](https://github.com/yetonemore/yom-conference), or email [dev@yetonemore.com](mailto:dev@yetonemore.com). Please include the version (`conference --version`), the bind address (`127.0.0.1` or wider), whether a reverse proxy sits in front, and a request trace with tokens removed.

Do not file a public issue that contains a token, a Gateway client secret, a session cookie, or a packet that includes private source.

## What you must set

- `CONFERENCE_AUTH_TOKEN` at least 24 characters, random, not `change-me`. `conference serve` refuses a non-loopback bind otherwise; loopback only warns. The check enforces length and the placeholder value, not randomness. Custom ASGI launchers do not run this CLI bind guard.
- `CONFERENCE_HOST=127.0.0.1` unless you have a reason to listen wider. `0.0.0.0` is every interface on the machine.
- TLS in front of any listen that leaves a trusted LAN. Plain HTTP does not mark the session cookie Secure.
- `server.trusted_proxies` contains only the reverse proxy (loopback by default). A phone, a LAN subnet, or the open internet must not be in that list. Clients in the list may set `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Forwarded-For`, `X-Forwarded-Prefix`, and `X-YOM-Owner-Assertion`.
- Keep the Gateway client token and assertion secret in environment variables or an untracked `.env`. Never in `config.yaml`, never in a chat, never in git.

## What the process promises

- Unlock is a POST. `?code=` links are single use and short lived. The access token is not placed in the URL.
- The session cookie is a random id. The database stores a hash. Flags are HttpOnly and SameSite=Lax.
- Failed unlock attempts are rate limited per client.
- The auth and Uvicorn log filters redact `code=` and `token=` query values; they are not general-purpose secret scrubbers. Proxy logs and other loggers need their own controls. Do not record raw query strings containing those values.
- Gateway assertions use HMAC-SHA256 and `compare_digest`. The minting helper allows 1–60 seconds; the verifier currently also accepts a signed zero-second lifetime and allows 30 seconds of clock skew. A nonce is remembered until expiry plus skew in the current process only. Replays are rejected there; restart or another worker has a fresh cache. Run a single worker and do not treat this as persistent replay prevention.
- Invalid assertions grant no access. A valid standalone session cookie can still authenticate the same request. Present cross-origin headers are checked before state-changing requests; requests without an Origin header are allowed.
- With `CONFERENCE_GATEWAY_ASSERTION_SECRET` unset, prefix and assertion headers are ignored.
- Anonymity redaction runs in code on the way out to other seats. Your view keeps the original. The chair egress audit records that something was removed. It does not record the matched text.
- The `rsync` path in `deploy/install.sh` excludes `.env`, `config.yaml`, `sessions/`, and `logs/`. Its copy fallback does not exclude `config.yaml` or `.venv`. Install `rsync`, back up runtime data before upgrades, and keep the source checkout separate from `APP_DIR`. Installer overrides do not rewrite the systemd unit; see [deploy/README.md](deploy/README.md).

## What this preview does not do

- It does not authenticate more than one operator. Anyone who has the unlock token is the operator.
- It does not sandbox a model CLI. Room isolation is Yet One More Remote's job. Yet One More Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines. Conference Room refuses to treat a non-room-capable agent CLI as a room seat, and it does not pass a flag that skips permission prompts.
- It does not proxy one person's model subscription to other people. The Gateway token you create should be read, dispatch, and stop only, for your own Gateway.
- It does not encrypt `sessions/` or `logs/` at rest. Those files contain the brainstorm. Protect the disk. `logs/minutes/` is not gitignored; review and exclude private output before staging.
- It does not discover every secret in arbitrary prompts or replies. Anonymity strips identities, not all sensitive content. Never Send filtering depends on the operator's patterns and context tags.
- It does not make a model's `options.api_base` secure automatically. Use loopback for local servers and HTTPS for remote endpoints; do not embed credentials in the URL.

## Secrets checklist before you publish a fork

- No `.env`, no `config.yaml` with live keys, no `sessions/*.db`.
- No private addresses, tailnet names, or home-directory paths in committed examples. Use `gateway.example.com`, `conference.example.com`, and the documentation ranges `203.0.113.0/24` and `198.51.100.0/24`.
- `pytest -q` passes in mock mode with Gateway variables unset.
