# Participants

**Developer Preview.** How a seat joins a Yet One More Conference Room session (`yom-conference`). This note describes the adapters that ship now and the ones that are only planned. See [ARCHITECTURE.md](ARCHITECTURE.md) for the current implementation.

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference)

One participant interface. Every way of reaching a model is an adapter behind it. The round loop does not hard-code vendors. Conference Room keeps its own parallel round, the human keep/drop gate, chair synthesis, and the minutes. It imports nothing from Yet One More Remote, Yet One More Relay, or Yet One More Bot.

Nothing in the runtime assumes one operator's house style. Short role prefixes and pasted header blocks are absent from core code, defaults, the preamble, labels, and tests that define product behaviour. An installation may add them only as an **optional identity pack**: a preset data file, off by default, that adds extra strip patterns. The example pack ships as `example_prefixes` and stays off until `anonymity.identity_packs` names it.

## Supported and planned adapters

| Kind | Status | How it answers |
|------|--------|----------------|
| `mock` | Supported | Canned text. Tests and `conference demo`. |
| `model` | Supported | LiteLLM: your API keys, OpenRouter, or a local server such as Ollama, LM Studio, llama.cpp, or vLLM. |
| `gateway` | Supported, opt-in | HTTPS client. Yet One More Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines. |
| `relay` | Supported | Manual paste. You copy a self-contained transcript into a web chat and paste the reply back. |
| `remote` | Planned | A local Yet One More Remote with no Relay hub. Not shipped. |
| `acp` | Planned | An ACP client. Not shipped. |
| `a2a` | Planned | Remote agents. Not shipped. |
| `yombot` | Planned | A Yet One More Bot seat. Not shipped. |

Not in this preview: automating a logged-in web chat, CAPTCHA or bot-detection work, storing consumer login tokens, any proxy where one person's plan serves others, MCP as a participant, and `litellm[proxy]` or other enterprise extras.

## Interface

`Expert` has `kind` (default `model`) and `options` (non-secret, kind-specific). The defaults allow saved records without these fields to load.

- `prepare(listing=None)` validates settings at session creation. A model seat with `options.api_base` checks HTTP reachability without spending a completion. A separate Test button remains planned.
- `ask(packet, round_number, timeout_s)` returns a Take. The caller turns errors, empty answers, timeout, and cancellation into FAILED takes. A non-empty answer is KEPT pending human curation. A relay seat instead waits in PENDING until the operator pastes an answer.
- `cancel()` is idempotent and a best-effort remote stop. The runner's deadline is the authority.
- `close()` is idempotent.
- Capability flags describe what Conference permits: `stateless`, `streams`, `progress`, `tools`, `priced`. `tools` is false for every seat in this preview.
- A Take records telemetry that stays off the panel: elapsed time, dispatch id, stop reason, and cost when known.

## Choosing seats

The engine does not hard-code vendors. The example config supplies three editable model rows.

The new-session screen offers those configured rows, eligible connected agents from Gateway, and up to two manual relay seats. You choose the panel up to `session.max_experts` (default 5). Eligible but offline connected agents are disabled. Non-room-capable agent CLIs are omitted. Legacy Gateways without `room_capable` fields offer only dedicated `room-*` profiles.

A Gateway row stores `machine_id` and `surface_id` in `options`, and may carry model metadata from the listing. It does not choose launch paths or permission flags. Gateway seats require `gateway.opt_in_accepted: true` and the Gateway URL and token. Real calls additionally require `CONFERENCE_PROVIDER_MODE=live`.

Live Gateway seats default to 10 minutes, and model seats to 120 seconds. Positive per-seat overrides are capped at 20 minutes. Explicit non-positive engine or adapter timeout values can disable the deadline. The web form treats non-positive input as unset. See [ARCHITECTURE.md](ARCHITECTURE.md) for the current settings.

## Gateway adapter

Conference Room talks to Yet One More Relay over HTTPS (adapter kind `gateway`). Relay routes each request to an eligible agent profile on a connected Yet One More Remote machine. Conference Room does not run the model or the agent CLI itself.

- Dispatch with `POST /control/v1/dispatch`, always with `background: true`, and never a `conversation_id`, `notify_kind`, or `notify_target`. Each round uses a fresh dispatch id. A retry gets a new id.
- Wait with `POST /control/v1/dispatch/wait`, long-poll, batched across seats, staying under the Gateway rate limit (30 requests a minute).
- Read the full reply by paging `GET /control/v1/dispatch/{id}/result`. Stop with `POST /control/v1/dispatch/{id}/stop`.
- Seats come from `GET /control/v1/machines`.
- **State map.** `completed` with non-empty text is KEPT. `completed` with empty text, `failed`, `rejected`, `offline`, `interrupted`, `partial`, `stopped`, and still running at the deadline are all FAILED. `busy` is an `error_code` on `rejected`, and the same FAILED behaviour applies. Partial text is visible to the operator only, and is never sent back to the panel.
- **HTTPS only.** Call the Gateway HTTPS front, for example `https://gateway.example.com`.
- Packets stay under the Gateway body cap (65536 bytes).
- Credentials: a dedicated Gateway client token with only read, dispatch, and stop scopes, kept in `.env`.

Starting a round launches an in-process task and returns the page at once. Per-seat state is queued, running (elapsed time plus the last progress line), done, or failed. The page refreshes a small section every 2 seconds. Without JavaScript it falls back to a meta refresh. There is a cancel button per seat and one for the whole round. Each finished seat is saved as it lands, under the session lock.

After a crash or restart, any seat still running is marked FAILED and its dispatch is stopped where possible. You press the button again. Nothing continues on its own. There is no durable job queue.

## Anonymity and labels

Anonymity is optional and per session. You can see it and change it in the interface.

Optional anonymity removes configured participant identities from the answers sent back to the panel. You, as the operator, still see which model wrote each answer.

The room preamble holds only the room's working rules: plain text, no tools, no files, no commands, no messages. No line asks a seat to sign, to withhold a signature, or to open with a prefix. Identity is handled by code.

**Anonymity on.** Code builds the copy the panel and the transcript see:

- It removes leading and trailing signature lines that are only one of this seat's own names, including a line wrapped in markdown emphasis.
- It replaces this seat's own names, as whole words, with `Expert N`.
- The name list comes from that seat's display name, model id, and `surface_id`. A Gateway listing fills those same fields when the seat record is thin. A vendor prefix inside an id is not a separate name. Other seats' names, and other products' names, stay as written, so a debate about vendors stays intact.
- The operator sees the original, plus an "identity redacted" marker when anything was changed.
- If redaction leaves nothing, the take is FAILED. The original is kept for the operator.

An optional identity pack, off by default, may add extra strip patterns (for example a pasted header block). It is data, not product behaviour. The shipped example is `example_prefixes`.

**Anonymity off.** Conference labels each answer itself. The default label is `Seat N · <display name>`. The label format is a per-session setting. No participant is asked to name itself. Nothing is stripped.

## Sign-in

The phone path may cross more than one private network:

- submit the long-lived unlock token by POST; single-use unlock codes can appear in URLs;
- the cookie holds a random server-side session id (`HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS), never the long-lived token;
- auth and Uvicorn logs redact `code` and legacy `token` query values; proxy logs need separate review;
- `conference serve` refuses non-loopback binding with a default or too-short token;
- POSTs with an Origin header must pass the origin check; absent Origin headers are allowed.

See [SECURITY.md](../SECURITY.md) for the trust boundaries and remaining limitations.

## Room mode

Isolation is Yet One More Remote's responsibility, not something this repository implements or certifies. Conference Room requests room mode and filters the picker using Relay's advertised capabilities. Conference Room has no CLI launcher and cannot independently prove the remote working folder or permission mode.

Yet One More Relay routes requests to eligible agent profiles running on connected Yet One More Remote machines. Advertise `room_capable: true` only after you have checked that the profile uses an empty scratch working folder, a deny-class or read-only permission mode (never a bypass mode), user-level instruction files switched off, and no phone notification. Deny-class is not the same as "no tools": read-only tools may still run unless the profile removes them.

Conference Room omits agent CLIs marked `room_capable: false` and relies on the listing's accuracy. If no connected agent advertises `room_capable`, the picker offers dedicated `room-*` profiles instead. There is no fixed count. Adding or retiring those profiles is a Yet One More Remote and Relay operation.

Before a live round, run a supervised dry round with a harmless question and a deliberate read attempt that must fail or be refused, and check that nothing notifies the phone. The local mock tests do not prove those remote properties.

## Setup

- Create a Conference client token on the Gateway with only read, dispatch, and stop scopes.
- Keep configured model rows for a mixed panel, or use `panel: []` for a Gateway or relay-only picker. Choose the seats on the new-session screen.
- Set `gateway.opt_in_accepted: true` only after you accept the terms of the accounts you connect.
- Set `CONFERENCE_GATEWAY_URL` to the Gateway HTTPS origin, for example `https://gateway.example.com`, and keep `CONFERENCE_GATEWAY_TOKEN` in the environment or an untracked `.env`.
- Set `CONFERENCE_PROVIDER_MODE=live` for real calls. Mock mode substitutes mock answers.
