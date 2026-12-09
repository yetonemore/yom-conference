# Quick install

**Developer Preview.** These steps run Yet One More Conference Room (`yom-conference`) on one machine, first with mock seats, then with real models, then behind [Yet One More Relay](https://yetonemore.com/yom-gateway/).

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference) · [Security](../SECURITY.md)

Use Python 3.11 for this preview. Newer versions are not covered by the documented dependency validation. The pinned LiteLLM range is tested on 3.11. Install with `pip install -e ".[dev]"`.

## 1. Install

From a checkout of this repository:

```bash
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

`[dev]` adds pytest and the Playwright Python package; the Chromium download is optional and separate (`python -m playwright install chromium`). Browser tests skip when their prerequisites are absent. Skip `[dev]` on a server and use `pip install -e .` there. The optional QR extra is `pip install -e ".[qr]"` (`qrcode`). The server install script is [deploy/install.sh](../deploy/install.sh), described in [deploy/README.md](../deploy/README.md).

## 2. Configure

```bash
cp config.example.yaml config.yaml    # Windows: copy config.example.yaml config.yaml
cp .env.example .env                  # Windows: copy .env.example .env
```

`config.yaml` and `.env` are gitignored. Edit `.env`:

- `CONFERENCE_AUTH_TOKEN` — at least 24 characters before the process will listen on anything other than loopback. `change-me` is refused for a wide bind.
- `CONFERENCE_PROVIDER_MODE` — leave `mock` until the page works.
- `CONFERENCE_HOST` — leave `127.0.0.1` while you are trying it.

`config.example.yaml` is a three-seat mock-shaped panel (`openai/gpt-4o-mini`, `anthropic/claude-sonnet-4-5`, `xai/grok-3-mini`). In mock mode those strings are labels. In `live` mode LiteLLM calls them, so set the matching provider key in `.env`. For a local server, put `api_base` inside that seat's `options`, not alongside `model`:

```yaml
panel:
  - seat: 1
    alias: local-model
    kind: model
    model: openai/your-loaded-model
    options:
      api_base: http://127.0.0.1:1234/v1
```

Replace the model name and port with your server's values. Keep keys in the environment, not in `options`; an OpenAI-compatible route may require `OPENAI_API_KEY` even when the local server accepts a dummy value.

The example also has:

- `anonymity.identity_packs: []` — extra prefix stripping stays off. The shipped example pack is named `example_prefixes`.
- `gateway.opt_in_accepted: false` — Gateway seats do not appear on the new-session screen.
- `server.trusted_proxies` — loopback only. A phone is not a trusted proxy.

## 3. Run locally

```bash
conference serve
```

The same process is `python -m conference_engine serve`.

Open `http://127.0.0.1:8080`, post the unlock token, and start a session. Pick the mock seats, run a round, keep one answer, run another round. Minutes land under `logs/minutes/`. Working state is `sessions/conference.db`. Sessions and resource logs are gitignored, but minutes are not: review and exclude private output before staging files.

Other commands:

| Command | What it does |
|---------|----------------|
| `conference demo` | Scripted mock session in the terminal |
| `conference unlock-link` | One-tap unlock URL for each `server.base_urls` entry (10 minutes, at most 15) |
| `conference steno SESSION_ID` | Rebuild the markdown record for a stored session |
| `pytest -q` | Unit suite. No API key and no live Gateway |

`serve` prints a short-lived `?code=` link. That code is single use. The access token itself is never put in a URL.

## 4. Reach it from a phone on your LAN

Only after the token is strong:

```bash
# .env
CONFERENCE_HOST=0.0.0.0
CONFERENCE_BASE_URLS=http://203.0.113.10:8080
```

Use your machine's real address in `CONFERENCE_BASE_URLS`. `203.0.113.10` is a documentation address, not a host you should copy. Then `conference unlock-link` prints a URL the phone can open.

Plain HTTP does not mark the session cookie Secure. Put TLS in front before you leave a trusted LAN. `deploy/Caddyfile` is the recommended reverse proxy. Direct TLS is `CONFERENCE_TLS_CERTFILE` and `CONFERENCE_TLS_KEYFILE`.

## 5. Seat real models

Set `CONFERENCE_PROVIDER_MODE=live` and add keys to `.env`. A local OpenAI-compatible server is still a `model` seat: set its `model` string and `options.api_base` in `config.yaml`. Model seats use `session.expert_timeout_s` (default 120 seconds) unless a per-seat timeout overrides it. Positive per-seat overrides are capped at 1200 seconds; non-positive engine or adapter values can disable the deadline. An enabled timeout produces a failed take without discarding the other answers.

## 6. Connect through Yet One More Relay

Two different jobs. You can do either, or both. (Configuration and environment variable names retain the historical `gateway` key.)

### A. Relay hub as a participant (seats)

Yet One More Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines. Conference Room asks for a room-safe turn and waits. Models and agent CLIs do not run inside Relay.

1. On the Gateway, create a client token with only read, dispatch, and stop.
2. In `.env`:

   ```bash
   CONFERENCE_GATEWAY_URL=https://gateway.example.com
   CONFERENCE_GATEWAY_TOKEN=replace-with-the-client-token
   ```

   The URL must be HTTPS. An ordinary cleartext URL disables the Gateway client; `.test` and `.invalid` hosts are reserved for test fakes.
3. In `config.yaml` set `gateway.opt_in_accepted: true` after you have read the terms of the accounts you are connecting. Set `CONFERENCE_PROVIDER_MODE=live` to make real calls; mock mode substitutes mock answers even for Gateway seats.
4. Restart `conference serve`. The new-session screen lists eligible connected agents. Tick the live room-capable ones; older Gateways without capability fields offer only dedicated `room-*` agent CLIs.

Details of room isolation (empty working folder, no permission-bypass flag, no phone notification) are in [PARTICIPANTS.md](PARTICIPANTS.md).

### B. Gateway as the front door (one sign-in)

Bind Conference to `127.0.0.1`. The Gateway proxies `https://gateway.example.com/s/conference/` to that port and strips the prefix. Set:

```bash
CONFERENCE_GATEWAY_ASSERTION_SECRET=replace-with-a-long-random-secret
CONFERENCE_GATEWAY_PUBLIC_ORIGIN=https://gateway.example.com
```

The assertion secret is not the unlock token. Only a peer in `server.trusted_proxies` (loopback by default) may send `X-Forwarded-*` or `X-YOM-Owner-Assertion`. The wire format, the 60-second token, and a test vector are in [GATEWAY-SERVICE-CONTRACT.md](GATEWAY-SERVICE-CONTRACT.md).

With the secret unset, Conference ignores the prefix and owner-assertion headers and uses standalone authentication. Ordinary forwarded host, scheme, and client headers still work for trusted proxy peers; they do not require the assertion secret.

## 7. Check the install

```bash
pytest -q
conference demo
```

Both should succeed with `CONFERENCE_PROVIDER_MODE=mock` and with no Gateway variables set; optional checks skip when their prerequisites are absent. If importing LiteLLM fails, check the active virtual environment and the pinned range in `requirements.txt` (`litellm>=1.109.1,<1.110.0`), then inspect the actual import error.
