# Architecture

Yet One More Conference Room is a single Python process. It stores the live session in SQLite, talks to models through adapters, and writes markdown when a round is worth keeping. The browser is a small FastAPI app (HTMX, no build step). This document is the map. Seat kinds and room isolation are specified in [PARTICIPANTS.md](PARTICIPANTS.md). The front-door wire format is [GATEWAY-SERVICE-CONTRACT.md](GATEWAY-SERVICE-CONTRACT.md).

**Developer Preview.** Names below match this tree. A later release may split a package, not the ideas.

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference) · [Security](../SECURITY.md)

## Session flow

```
unlock → new session → round → your keep/drop → next round
                              ↘ chair synthesis (when you ask)
                              ↘ markdown minutes
```

1. **Unlock.** `POST /unlock` checks the access token or a one-time code. The cookie is a random id. The server stores only a hash. Restart does not sign you out until `session_ttl_s` (default 7 days).
2. **New session.** You set the question, anonymity, the seat list (at most `max_experts`, default 5), an optional chair, and optional template fields (preamble, minutes guidance, label format). The minutes-guidance box on the form is still labeled Secretary default; it is standing instruction for the minutes, not a separate role.
3. **Round.** The runner builds a packet for each seat, applying its context-access and Never Send policies, and asks the seats in parallel in the background. The page returns immediately and refreshes seat state. Cancel is per seat or for the whole round.
4. **Curation.** You keep or drop each take. The next round is refused until the previous round is curated. A timed-out, empty, or errored take is FAILED and is not sent back to the panel as an answer.
5. **Chair synthesis.** Optional. One selected seat writes a chair synthesis from the kept record. The screen labels this Chair Synthesis: decisions, dissent, and open questions. You can export it as markdown. The chair does not run by itself between rounds.
6. **Minutes.** Conference writes markdown minutes under `paths.artifacts_dir` (default `logs/minutes`). File names include `CONFERENCE_MACHINE` (default `local`). A resource log line per finished round goes to `paths.resource_log_dir`.

A crash or restart marks any seat that was still running as FAILED and stops its Gateway dispatch when it can. You press the button again. There is no job queue that continues on its own.

## Participant model

A seat is an `Expert`: a `kind` plus non-secret `options`. The round loop does not branch on vendor.

| Kind | Status in this preview | How it answers |
|------|------------------------|----------------|
| `mock` | Shipped | Canned text. Tests and `conference demo`. |
| `model` | Shipped | LiteLLM. API keys, OpenRouter, Ollama, LM Studio, llama.cpp, vLLM. |
| `gateway` | Shipped, opt-in | HTTPS client to Yet One More Relay control API (historical `gateway` key). |
| `relay` | Shipped as a paste seat | You copy a self-contained transcript into a web chat and paste the reply back. |

The room does not launch a model CLI itself. Yet One More Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines. Those machines supply the working folder and the permission mode. Conference Room only sends the packet and reads the text.

Gateway calls:

- `POST /control/v1/dispatch` with `background: true`, and never a `conversation_id` or a phone notify target
- `POST /control/v1/dispatch/wait` to long-poll
- `GET /control/v1/dispatch/{id}/result` to page the reply
- `POST /control/v1/dispatch/{id}/stop` on cancel or deadline
- `GET /control/v1/machines` for the picker

An agent CLI the Gateway marks `room_capable: false` is not offered for a room-mode seat. If no connected agent advertises the capability field, only dedicated `room-*` ids are offered as a legacy fallback. Credentials are `CONFERENCE_GATEWAY_URL` and `CONFERENCE_GATEWAY_TOKEN` in the environment, not in `config.yaml`. Real calls also require `CONFERENCE_PROVIDER_MODE=live`; mock mode substitutes mock answers.

## Round orchestration

The packet is built by `packet_builder`. Kept takes from the last `verbatim_rounds` rounds (default 2) go out verbatim, subject to anonymity and per-seat egress filtering. Older rounds use structured rolling minutes when available, otherwise kept counts and your directives. `packet_format` is `combined` (one transcript) or `per_take`.

The default deadline is `expert_timeout_s=120` seconds for model seats and 600 seconds for live Gateway seats. Positive per-seat overrides are capped at 1200 seconds. Non-positive engine or adapter timeout settings can disable the bound; the web picker treats a non-positive value as unset. When an enabled deadline fires, that seat is FAILED and the round continues with whoever answered.

Parallelism is in-process. Per-seat state is queued, running, done, or failed. The browser polls a small section. Without JavaScript the page still posts forms and follows redirects.

What the panel must not see:

- the unlock token, Gateway token, or assertion secret
- another seat's private options
- tool output from the Gateway host (room mode is supposed to refuse that)
- a seat's own display name, model id, or `surface_id` when anonymity is on

The supervisor view is the opposite: you always see the alias, the model, and whether redaction changed the text.

## Optional anonymity

Anonymity is a switch on the session, defaulting from `session.anonymity_default` (the example turns it on). You can flip it mid-session. The change is a line in the minutes.

When it is on, code — not a line in the prompt — builds the copy the other seats see:

- Leading or trailing signature lines that are only this seat's own names are removed, including a line wrapped in markdown emphasis.
- This seat's own names are replaced, as whole words, with `Expert N`.
- Names come from the display name, the model id, and the `surface_id`. A vendor prefix inside an id is not a separate name. Other seats' names stay, so a debate about vendors stays intact.
- If redaction leaves nothing, the take is FAILED. You still have the original.

An identity pack adds more patterns. The file `identity_packs/example_prefixes.yaml` strips short role prefixes. Neutral examples of that shape are `[Model A]:` and `Reviewer:`. It also strips a dense pasted header. `anonymity.identity_packs` is empty in the example config, and the engine default is empty. Naming `example_prefixes` is an installation choice. It is not applied to a stock session.

`never_redact` on a session is a list of phrases anonymity must leave untouched.

## Gateway service contract

Running *behind* the Gateway is separate from using it as a seat.

```
browser → https://gateway.example.com/s/conference/...
gateway → http://127.0.0.1:<port>/...     (prefix removed)
```

Conference honours `X-Forwarded-Prefix` and `X-YOM-Owner-Assertion` only when both are true:

1. The TCP peer is in `server.trusted_proxies` (default `127.0.0.1` and `::1`).
2. `CONFERENCE_GATEWAY_ASSERTION_SECRET` is set.

Ordinary forwarded host, protocol, and client-address headers are accepted from trusted proxies independently of that secret, for standalone TLS proxying.

The assertion is `v1.<payload>.<hmac>`, with audience `conference` and a nonce. Minting allows a lifetime of 1–60 seconds; the preview verifier also accepts a signed zero-second lifetime and permits ±30 seconds of clock skew. Replay protection is process-local and resets on restart. A bad assertion falls through to cookie authentication, then to the unlock page if no valid cookie exists. `/health` and `/static/*` stay open.

Unset secret means standalone: prefix and assertion headers are ignored, and links stay root-absolute (`/sessions/...`). There is no process-wide URL prefix.

`CONFERENCE_GATEWAY_PUBLIC_ORIGIN` (for example `https://gateway.example.com`) is accepted as the browser Origin when the peer is trusted and the secret is configured, before assertion or cookie authentication. This does not itself grant access.

The byte-level test vector is in [GATEWAY-SERVICE-CONTRACT.md](GATEWAY-SERVICE-CONTRACT.md). Implement the Gateway side against that vector, not against a private deployment.

## Process layout

| Path | Role |
|------|------|
| `src/conference_engine/cli.py` | `serve`, `demo`, `run`, `unlock-link`, `steno` |
| `src/conference_engine/web/` | FastAPI routes, templates, static kit |
| `src/conference_engine/round_manager.py` | Round lifecycle and the curation gate |
| `src/conference_engine/participants.py` | Seat kinds |
| `src/conference_engine/gateway.py` | Gateway HTTP client. Tests inject a mock transport |
| `src/conference_engine/identity.py` | Anonymity redaction |
| `src/conference_engine/stenographer.py` | Markdown minutes |
| `src/conference_engine/web/gateway_front.py` | Front-door assertion verifier |
| `sessions/` | SQLite. Gitignored |
| `logs/minutes/`, `logs/resources/` | Durable output. Resource logs are ignored; minutes are not, so exclude private output before staging |
| `deploy/` | systemd unit, install script, Caddy example |

`dispatcher_hook.prepare_prompt` is a passthrough. A future cleanup step can sit there. This preview does not reformat your question before the room sees it.
