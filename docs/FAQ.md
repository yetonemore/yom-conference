# FAQ

**Developer Preview.** Install steps are in [QUICK-INSTALL.md](QUICK-INSTALL.md). The threat model is in [SECURITY.md](../SECURITY.md).

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference)

## Does a round call the models by itself?

A round starts when you press the button. After that, the seats run in parallel and the page updates. The *next* round does not start until you keep or drop the takes. The chair synthesis does not run unless you request it. A restart does not resume a half-finished seat.

## Can I use it without Yet One More Relay?

Yes. Mock mode and LiteLLM seats are the standalone product. Leave `gateway.opt_in_accepted` false and do not set `CONFERENCE_GATEWAY_URL` (config and environment keys retain the historical `gateway` identifier). You still get rounds, curation, anonymity, minutes, and the phone page.

## How do Grok, Claude, Qwen, and Gemini join?

Two supported ways. Put a LiteLLM model string on a `model` seat and supply that vendor's API key. Or run [Yet One More Relay](https://yetonemore.com/yom-gateway/), give Conference Room a read/dispatch/stop token, and tick the connected agents Relay lists as room-capable. Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines. Conference Room does not store those vendors' login tokens and does not automate a web chat.

## What does anonymity actually hide?

It hides a seat's own names from the copy that goes back to the other seats. Your screen still shows the alias and the model. It does not hide the question, and it does not hide other products' names that the seat wrote on purpose. Turn it off when you want every seat to see every signature. The optional `example_prefixes` pack also strips short role prefixes and a pasted header block. It is off unless you name it in `config.yaml`.

## Where do the minutes go?

Markdown under `logs/minutes/` (the `paths.artifacts_dir` setting). One resource-log line per finished round goes under `logs/resources/`. SQLite working state is `sessions/conference.db`. Sessions and resource logs are gitignored; minutes are not. Review and exclude private minutes before staging files. With `rsync` installed, [deploy/install.sh](../deploy/install.sh) preserves all three on reinstall; see the [deployment cautions](../deploy/README.md).

## Why is the cookie not marked Secure on my LAN?

The cookie is Secure only when the request is HTTPS, or when a *trusted* proxy sets `X-Forwarded-Proto: https`. A phone on plain HTTP is not a trusted proxy, so the browser can store the cookie without the Secure flag. Terminate TLS at Caddy (or at `conference serve` with `CONFERENCE_TLS_*`) before you leave a network you trust.

## Can I put my own reverse proxy in front?

Yes. Proxy to `127.0.0.1` and the port in `.env`. Add that proxy's address to `server.trusted_proxies` if it will set `X-Forwarded-Proto` or `X-Forwarded-Host`. Do not add your LAN subnet. If the proxy is Yet One More Relay and you want single sign-on, also set the assertion secret and follow [GATEWAY-SERVICE-CONTRACT.md](GATEWAY-SERVICE-CONTRACT.md). Any other proxy should leave `CONFERENCE_GATEWAY_ASSERTION_SECRET` unset so forged assertion headers are ignored.

## What Python version should I pin?

Use Python 3.11 for this preview. Newer versions are not covered by the documented dependency validation. The dependency pin is `litellm>=1.109.1,<1.110.0`. Do not float LiteLLM past that range and expect this preview's tests to match. Install with `pip install -e ".[dev]"`. `pytest -q` is the check. It does not need a key.

## The new-session page shows no Gateway seats. Is that a failure?

No. That is the default. Seats appear only when `gateway.opt_in_accepted` is true and both `CONFERENCE_GATEWAY_URL` and `CONFERENCE_GATEWAY_TOKEN` are set to a usable HTTPS Relay hub. Non-room-capable agent CLIs are omitted; eligible but offline connected agents are disabled. If Relay cannot be reached, the page shows an error and no Relay hub offers. Older builds with no `room_capable` fields are limited to dedicated `room-*` agent CLIs. Set `CONFERENCE_PROVIDER_MODE=live` to call them; mock mode still returns mock answers. Yet One More Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines.

## What is in scope for this preview, and what is not?

In scope: mock and live model seats, an opt-in Relay hub seat, a paste relay, human keep/drop, optional anonymity, chair synthesis, markdown minutes, loopback or LAN hosting, and the Relay front-door contract.

Not in this process: launching vendor CLIs, automating a logged-in web chat, a multi-user account system, or a second product that watches your whole fleet. Those belong to other Yet One More components, or they are intentionally absent. Web-chat automation is out on purpose.
