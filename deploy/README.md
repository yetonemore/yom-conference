# Deploy

**Developer Preview.** Generic Ubuntu layout for Yet One More Conference Room. The script uses the system
Python and a virtualenv. It does not install conda, pyenv, or a browser.
Use Python 3.11 for the tested dependency range, and install `rsync` before running the installer.

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference) · [Security](../SECURITY.md)

| File | Purpose |
|------|---------|
| `install.sh` | Copy the checkout to `/opt/conference`, create the service user, install dependencies, enable systemd |
| `conference.service` | systemd unit. Bind address comes from `/opt/conference/.env` |
| `Caddyfile` | Automatic HTTPS reverse proxy to loopback |

## Install

From a checkout of this repository, on the host:

```bash
sudo bash deploy/install.sh
sudo nano /opt/conference/.env
sudo systemctl start conference.service
journalctl -u conference -f
```

Set `CONFERENCE_AUTH_TOKEN` to a random string of at least 24 characters
before you bind anything other than `127.0.0.1`. With `rsync` installed,
`install.sh` preserves `logs/`, `sessions/`, `config.yaml`, and `.env`.
The copy fallback excludes `.env`, `sessions/`, and `logs/`, but can overwrite
`config.yaml` or copy a checkout's `.venv`; do not rely on it for upgrades.
Back up runtime data first, keep the source checkout outside `APP_DIR`, and
use the default layout unless you have reviewed the script.

Overrides: `APP_DIR` (default `/opt/conference`) and `SERVICE_USER`
(default `conference`) affect the installer, not the copied systemd unit.
If you override either, update the unit's user, group, paths, and command
before starting it, then run `systemctl daemon-reload`.

## HTTPS

1. **Caddy in front (recommended).** Leave the engine on loopback. Edit the
   domain in `Caddyfile`, copy it to `/etc/caddy/Caddyfile`, and reload
   Caddy. DNS must already point at the host. Run `caddy validate` before
   reloading. The example does not enable access logging; if you enable it,
   configure and validate redaction of both `code` and legacy `token` query
   values for your Caddy version. The app's log filter does not protect proxy logs.
2. **Direct TLS.** Set `CONFERENCE_TLS_CERTFILE` and
   `CONFERENCE_TLS_KEYFILE` in `.env`. `conference serve` then speaks TLS
   itself.

## Sign-in

`conference serve` prints a one-time `?code=` link (60 seconds, single use).
`conference unlock-link` prints a longer one-tap link (10 minutes, at most
15) for every `server.base_urls` entry. The cookie holds a random session
id (HttpOnly, SameSite=Lax); SQLite stores only its hash. It is marked Secure only on a real
HTTPS request, or when a trusted proxy says the request was HTTPS. The
access token is not placed in a URL.

`CONFERENCE_HOST=0.0.0.0` listens on every interface. The default
`127.0.0.1` is this machine only. The unit file does not pin the host.

## Behind Yet One More Relay

Bind Conference to loopback and let the Gateway proxy
`/s/conference/`. Set `CONFERENCE_GATEWAY_ASSERTION_SECRET` to the shared
HMAC secret (not the unlock token) and, if you want that origin accepted,
`CONFERENCE_GATEWAY_PUBLIC_ORIGIN`. See the [Gateway service contract](../docs/GATEWAY-SERVICE-CONTRACT.md).
Use one service worker: assertion replay protection is process-local and resets on restart.

To use Gateway seats inside a room, also set `CONFERENCE_GATEWAY_URL`,
`CONFERENCE_GATEWAY_TOKEN`, and `gateway.opt_in_accepted: true`. Real Gateway
calls also require `CONFERENCE_PROVIDER_MODE=live`; mock mode substitutes mock answers.

## Resource log

Each completed round appends one JSON line to
`logs/resources/resources-<machine>-<YYYY-MM-DD>.log`. `wall_s` is round
latency, `cpu_s` is engine CPU, and `rss_mb` is process peak RSS (`null`
on Windows, filled on Linux). The `<machine>` label defaults to `local`.
Override it with `CONFERENCE_MACHINE`.

## Optional Telegram nudge

One-way "round N complete" message with a session link. Disabled unless
both `CONFERENCE_TG_BOT_TOKEN` and `CONFERENCE_TG_CHAT_ID` are set. The
link uses `CONFERENCE_PUBLIC_URL`. A failed send never blocks a round.
This is not a Telegram command channel.
