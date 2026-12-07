# Participants

**Developer Preview.** How a seat joins a YOM Conference Room session. This note describes the participant model and its historical roadmap; planned adapter work is not a shipped capability. This export includes mock, model, Gateway, and manual relay seats, session templates, and explicit chair synthesis. See [ARCHITECTURE.md](ARCHITECTURE.md) for the current implementation.

[Product page](https://yetonemore.com/conference-room/) · [Source repository](https://github.com/yetonemore/yom-conference)

One participant interface. Every way of reaching a model is an adapter behind it. The round loop does not hard-code vendors. Conference keeps its own parallel round, the human keep/drop gate, and the minutes. It imports nothing from Remote, Gateway, or YomBot.

Nothing in the runtime assumes one operator's house style. Short role prefixes and pasted header blocks are absent from core code, defaults, the preamble, labels, and tests that define product behaviour. An installation may add them only as an **optional identity pack**: a preset data file, off by default, that adds extra strip patterns. The example pack ships as `example_prefixes` and stays off until `anonymity.identity_packs` names it.

## 1. Interface

`Expert` has `kind` (default `model`) and `options` (non-secret, kind-specific). The defaults allow saved records without these fields to load.

- `prepare(listing=None)` validates settings at session creation. A model seat with `options.api_base` checks HTTP reachability without spending a completion. A separate Test button remains planned.
- `ask(packet, round_number, timeout_s)` returns a Take. The caller turns errors, empty answers, timeout, and cancellation into FAILED takes. A non-empty answer is KEPT pending human curation. A relay seat instead waits in PENDING until the operator pastes an answer.
- `cancel()` is idempotent and a best-effort remote stop. The runner's deadline is the authority.
- `close()` is idempotent.
- Capability flags describe what Conference permits: `stateless`, `streams`, `progress`, `tools`, `priced`. `tools` is false for every seat in v1.
- A Take records telemetry that stays off the panel: elapsed time, dispatch id, stop reason, and cost when known.

**Shipped kinds:** `mock`, `model` (LiteLLM: API keys, OpenRouter, and local servers), `gateway`, and `relay` (manual web-chat copy/paste).

**Planned, not shipped:** `remote` (a local Yom Remote with no Gateway), `acp`, `a2a`, `yombot`, `siwc` (Sign in with ChatGPT).

**Out, and not built:** web-chat automation of any kind, CAPTCHA or bot-detection work, storing Claude, Gemini, or Antigravity consumer tokens, any proxy where one person's plan serves others, Jules, a Claude `--cloud` follow-up, MCP as a participant, `litellm[proxy]` and enterprise extras, and cloud sessions (including a Qoder cloud adapter).

## 2. Slice 1 — the first real panel

The operator runs a session from their phone using their own subscriptions. They see each seat's progress, can cancel seats, keep or drop answers, and get minutes. Slice 1 introduced the Gateway path and phone sign-in; section 4 retains the later design roadmap, parts of which have now shipped.

### 2.1 Interface and registry

Move `mock` and `model` behind the interface with the same behaviour as before. Finished sessions stay final. An empty answer is FAILED. Cancel is FAILED.

### 2.2 Gateway adapter

A plain HTTP client to the Gateway control REST API:

- Dispatch with `POST /control/v1/dispatch`, always with `background: true`, and never a `conversation_id`, `notify_kind`, or `notify_target`. Each round uses a fresh dispatch id. A retry gets a new id.
- Wait with `POST /control/v1/dispatch/wait`, long-poll, batched across seats, staying under the Gateway rate limit (30 requests a minute).
- Read the full reply by paging `GET /control/v1/dispatch/{id}/result`. Stop with `POST /control/v1/dispatch/{id}/stop`.
- Seats come from `GET /control/v1/machines`.
- **State map.** `completed` with non-empty text is KEPT. `completed` with empty text, `failed`, `rejected`, `offline`, `interrupted`, `partial`, `stopped`, and still running at the deadline are all FAILED. `busy` is an `error_code` on `rejected`, and the same FAILED behaviour applies. Partial text is visible to the supervisor only, and is never sent back to the panel.
- **HTTPS only.** The control API rejects cleartext from loopback, so Conference calls the Gateway HTTPS front, for example `https://gateway.example.com`.
- Packets stay under the Gateway body cap (65536 bytes).
- Credentials: a dedicated Gateway client token with only read, dispatch, and stop scopes, kept in `.env`.

### 2.3 Background rounds

Starting a round launches an in-process task and returns the page at once. Per-seat state is queued, running (elapsed time plus the last progress line), done, or failed. The page refreshes a small section every 2 seconds. Without JavaScript it falls back to a meta refresh. There is a cancel button per seat and one for the whole round. Each finished seat is saved as it lands, under the session lock.

After a crash or restart, any seat still running is marked FAILED and its dispatch is stopped where possible. The human presses the button again. Nothing continues on its own. There is no durable job queue.

### 2.4 Who sits, chosen each session

The engine does not hard-code vendors. The example config supplies three editable model rows.

The new-session screen offers those configured rows, eligible Gateway surfaces, and up to two manual relay seats. The user chooses the panel up to `session.max_experts` (default 5). Eligible but offline Gateway surfaces are disabled; non-room-capable surfaces are omitted. Legacy Gateways without `room_capable` fields offer only dedicated `room-*` surfaces.

A Gateway row stores `machine_id` and `surface_id` in `options`, and may carry model metadata from the listing. It does not choose launch paths or permission flags. Gateway seats require `gateway.opt_in_accepted: true` and the Gateway URL/token; real calls additionally require `CONFERENCE_PROVIDER_MODE=live`. Other shipped row kinds are listed in section 1.

Live Gateway seats default to 10 minutes, and model seats to 120 seconds. Positive per-seat overrides are capped at 20 minutes. Explicit non-positive engine/adapter timeout values can disable the deadline; the web form treats non-positive input as unset. See [ARCHITECTURE.md](ARCHITECTURE.md) for the current settings.

### 2.5 Anonymity and labels, handled in code

Anonymity is a setting on each session, visible and changeable in the interface. It is optional. Sessions are customisable beyond that one switch (section 4).

The room preamble, and Remote's room card, hold only the room's working rules: plain text, no tools, no files, no commands, no messages. No line asks a seat to sign, to withhold a signature, or to open with a prefix. Identity is handled by code.

**Anonymity on.** Code builds the copy the panel and the transcript see:

- It removes leading and trailing signature lines that are only one of this seat's own names, including a line wrapped in markdown emphasis.
- It replaces this seat's own names, as whole words, with `Expert N`.
- The name list comes from that seat's display name, model id, and surface id. A Gateway listing fills those same fields when the seat record is thin. A vendor prefix inside an id is not a separate name. Other seats' names, and other products' names, stay as written, so a debate about vendors stays intact.
- The supervisor sees the original, plus an "identity redacted" marker when anything was changed.
- If redaction leaves nothing, the take is FAILED. The original is kept for the supervisor.

An optional identity pack, off by default, may add extra strip patterns (for example a pasted header block). It is data, not product behaviour. The shipped example is `example_prefixes`.

The whole-word rule in this section is the current behaviour; vendor and machine labels are not independently added to a seat's identity names.

**Anonymity off.** Conference labels each answer itself. The default label is `Seat N · <display name>`. The label format is a per-session setting. No participant is asked to name itself. Nothing is stripped.

### 2.6 Sign-in

The phone path may cross more than one private network, so this is part of slice 1:

- submit the long-lived unlock token by POST; single-use unlock codes can appear in URLs;
- the cookie holds a random server-side session id (`HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS), never the long-lived token;
- auth and Uvicorn logs redact `code` and legacy `token` query values; proxy logs need separate review;
- `conference serve` refuses non-loopback binding with a default or too-short token;
- POSTs with an Origin header must pass the origin check; absent Origin headers are allowed.

See [SECURITY.md](../SECURITY.md) for the trust boundaries and remaining limitations.

### 2.7 Room mode in Yom Remote

Isolation is an external Remote/Gateway responsibility, not something this repository implements or certifies. Conference requests room mode and filters the picker using the Gateway's advertised capabilities; legacy listings use dedicated `room-*` surfaces. Conference has no CLI launcher and cannot independently prove the remote working folder or permission mode.

The historical design expects the bridge to run each surface with a per-kind room recipe:

- an empty scratch working folder;
- a deny-class or read-only permission mode, never a bypass mode;
- user-level instruction files switched off, while the subscription login is kept;
- the room card prepended (working rules only).

Deny-class is not the same as "no tools". Read-only tools may still run unless the recipe removes them. The recipes that slice 1 starts from:

- Claude: a deny-class mode (`dontAsk`), and a way to start without the user-level instructions file while keeping the login.
- Qoder: `dont_ask`, and `--tools ""`, plus a config directory that keeps the login and drops the user-level instructions.
- Grok: `plan`.
- Antigravity: `agy --mode plan` with `--sandbox`, passed through the surface's extra arguments. Never pass a flag that skips permission prompts.

These are historical recipe proposals, not current CLI compatibility guarantees. The Gateway should advertise `room_capable: true` only after its operator validates a recipe. Conference omits surfaces marked false but relies on the listing's accuracy.

If no surface advertises `room_capable`, the picker offers dedicated `room-*` surfaces instead; there is no fixed count. Adding or retiring those surfaces is an external Gateway/Remote operation.

Before using a live recipe, the operator should run a supervised dry round with a deliberate read attempt that must fail or be refused, and check that no phone notification is sent. The local mock tests do not prove those remote properties.

### 2.8 Proof, before a real brainstorm

Hermetic tests, with no live vendor call:

- a fake Gateway covers every state in the map, result paging, stop on cancel and on deadline, `background: true` on every dispatch, no `conversation_id` ever sent, and a new id on retry;
- redaction cases, including "redaction leaves nothing";
- a round task saves a finished seat before slow seats return;
- restart marks running seats FAILED;
- the next round is refused without curation;
- the auth flow;
- the existing tests still pass.

Then a supervised dry round on the host, with a harmless question, on room-capable surfaces. It shows that a tool request fails closed and that nothing rings the phone.

### 2.9 Setup

- Create a Conference client token on the Gateway with only read, dispatch, and stop scopes.
- Keep configured model rows for a mixed panel, or use `panel: []` for a Gateway/relay-only picker. Choose the seats on the new-session screen.
- Set `gateway.opt_in_accepted: true` only after you accept the terms of the accounts you connect.
- Set `CONFERENCE_GATEWAY_URL` to the Gateway HTTPS origin, for example `https://gateway.example.com`, and keep `CONFERENCE_GATEWAY_TOKEN` in the environment or an untracked `.env`.
- Set `CONFERENCE_PROVIDER_MODE=live` for real calls; mock mode substitutes mock answers.

## 3. Decisions that settled the proposals

The three proposals agreed on the interface, the Gateway seat, and background rounds. Those parts stand as in section 2. Where they differed:

1. **Dedicated room isolation, through Remote room mode.** Ordinary coding sessions may expose their working folder and permissions. Conference selects advertised room-capable surfaces, with dedicated `room-*` surfaces as the legacy fallback. Actual isolation remains Remote's responsibility (section 2.7), not a property Conference can infer from a surface name.
2. **No bespoke CLI launcher inside Conference.** Remote is already the runner. A second one would mean adding each surface twice. Standalone use of subscriptions has two paths. One is a local Yom Remote (Remote installs alone and is the free first rung). The other is an ACP client, whose adapters are maintained by the vendors and the community. A vendor with no ACP support is reached, on its own, through Remote. This is revisited when that slice is built.
3. **Sign-in hardening is in slice 1.** It is small, and the phone may leave the private network.

Smaller choices, also settled:

- A public `room-format.schema.json` was proposed; that schema file is not shipped in this export.
- The local Remote seat waits until the bridge can open a silent conversation, so rounds never appear in the phone's chat list.
- The YomBot seat remains planned, not shipped.
- Chair synthesis was deferred from slice 1; this preview now includes an explicit supervisor-triggered synthesis run.

## 4. Historical roadmap after slice 1

These are design milestones, not a release checklist or delivery promise. Session templates, manual relay, several per-session settings, and explicit chair synthesis are already present. The standalone adapter additions, Test button, and published room-format schema described below remain planned; use section 1 and [ARCHITECTURE.md](ARCHITECTURE.md) for the shipped scope.

1. **Slice 2.** A session-settings screen, with templates that can be saved and reused. Every setting below is chosen per session and becomes part of the room-format schema: anonymity; maximum rounds; timeout per seat; the window of rounds sent word for word; chair on or off, and which seat; room preamble text; a role or instructions per seat; how answers are labelled. Also in this slice: a per-session list of phrases anonymity must leave untouched; the manual relay seat, whose copy is a self-contained transcript (what Conference is, the question, the round, the rules, including whether anonymity is on, and the kept answers so far); the add-participant screen (pickers fed by the Gateway, a plain-language warning with a checkbox for opt-in kinds, and a Test button); and an honest first run when there is no config.
2. **Slice 3.** The standalone path is honest end to end: an API key and a local server added from the screen, and the room-format schema published.
3. **Slice 4.** An ACP client (permission requests always denied, cancel through the protocol), plus a local Remote seat once the bridge has a silent-conversation flag.
4. **Slice 5.** A2A remote agents, and the YomBot seat (one way, an isolated thread, never the staff room) when YomBot work resumes.
5. **Slice 6, conditional.** Sign in with ChatGPT, only for a free local build with the token kept on the machine, after a fresh read of the vendor's terms.
6. **Hosting.** On a machine the owner already runs, loopback bind, an HTTPS front, the install script fixed. Specified to follow slice 1 once that slice is proved. Whether a host is up is an operator note, not part of this design.

## 5. Review

The historical review covered plan/sandbox modes, empty tool lists where supported, a dry-round read attempt, per-CLI user instructions, `busy` as an error code, and setup steps. Conference omits phone-notification fields from Gateway dispatches; absence of notifications and tool access on a live remote host still require operator verification.

The open questions from the first draft are settled in the sections above: slice 1 is the Gateway seat plus the phone screen; a round that is still running after a restart is marked FAILED; an empty folder is not enough on its own, which is why section 2.7 adds a per-kind recipe; a local ACP client is the later standalone path.