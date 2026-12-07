# Conference Room

**Developer Preview.** Repository: [`yom-conference`](https://github.com/yetonemore/yom-conference). This is an early public build of Conference Room, part of [Yet One More](https://yetonemore.com/conference-room/). APIs, defaults, and the Gateway wire contract can still change. Do not point an untrusted network at it. Read [SECURITY.md](SECURITY.md) before you bind anything other than loopback.

Conference Room is a human-gated brainstorm room. Several models answer the same question in a structured round. You keep or drop each answer. The room writes markdown minutes. Nothing is sent to the next round until you say so.

You can seat models you call directly (API keys, OpenRouter, or a local server such as Ollama, LM Studio, llama.cpp, or vLLM). Gateway routes requests to eligible agent profiles running on connected Yom Remote machines — Grok, Claude, Qwen, Gemini, and the other agent CLIs those machines already run. Anonymity is optional and per session: it removes configured participant identities from the answers sent back to the panel, and you still see who wrote each answer. A chair seat can write a chair synthesis after you have curated the round.

The phone page is the product. There is no separate app to install.

## What a session is

1. You write the question and tick who sits.
2. The room sends a packet to every seat in parallel, filtered for that seat's context-access policy.
3. You read every answer with the author's name visible to you.
4. You keep or drop. The next packet contains what you kept.
5. When you want a single write-up, you ask for chair synthesis. The minutes stay on disk as markdown.

If anonymity is on, the copy that goes back to the panel has that seat's own names removed. Your screen still shows who wrote what. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Try it on this machine

Use Python 3.11 for this preview. Newer versions are not covered by the documented dependency validation. Full steps are in [docs/QUICK-INSTALL.md](docs/QUICK-INSTALL.md).

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp config.example.yaml config.yaml
cp .env.example .env
# Edit .env: set CONFERENCE_AUTH_TOKEN to 24+ random characters.
# Leave CONFERENCE_PROVIDER_MODE=mock until you add real keys.
conference serve
```

Open `http://127.0.0.1:8080`. Mock mode needs no API key. `pytest -q` runs the suite the same way.

## Connect models

| How | When |
|-----|------|
| Mock | Development. No network calls. |
| LiteLLM model rows in `config.yaml` | Your own API keys, OpenRouter, or a local OpenAI-compatible server. |
| YOM Gateway | Gateway routes requests to eligible agent profiles running on connected Yom Remote machines, with optional room isolation. |
| Relay | Paste a self-contained transcript into a web chat and paste the reply back. |

Gateway seats stay hidden until you set `gateway.opt_in_accepted: true` and provide `CONFERENCE_GATEWAY_URL` plus `CONFERENCE_GATEWAY_TOKEN`. The Gateway URL must be HTTPS.

To publish the room behind the Gateway (one sign-in for the suite), bind Conference to loopback and follow [docs/GATEWAY-SERVICE-CONTRACT.md](docs/GATEWAY-SERVICE-CONTRACT.md).

## Documentation

- [docs/QUICK-INSTALL.md](docs/QUICK-INSTALL.md) — install, configure, run, put it behind the Gateway
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — sessions, seats, rounds, anonymity, the Gateway contract
- [docs/PARTICIPANTS.md](docs/PARTICIPANTS.md) — participant model and room isolation
- [docs/FAQ.md](docs/FAQ.md)
- [SECURITY.md](SECURITY.md)
- [CONTRIBUTING.md](CONTRIBUTING.md)
- [deploy/README.md](deploy/README.md) — Ubuntu, systemd, Caddy

Product page: <https://yetonemore.com/conference-room/>

Source: <https://github.com/yetonemore/yom-conference>

Gateway (source held for security review): <https://yetonemore.com/yom-gateway/>

## Licence

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The YOM names and logos are brand marks of Nikita Yu and are not covered by Apache-2.0.
