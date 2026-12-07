# Contributing

Conference Room (`yom-conference`) is a Developer Preview under Apache-2.0. Use Python 3.11. Issues and pull requests go to [yetonemore/yom-conference](https://github.com/yetonemore/yom-conference). Product context is on <https://yetonemore.com/conference-room/>.

## Before you open a pull request

1. Fork the repository and branch from `main`.
2. Use Python 3.11.
3. Install with `pip install -e ".[dev]"`.
4. Run `pytest -q`. Do not add a live vendor call or a live Gateway to the default suite. Inject a mock transport the way `tests/test_gateway.py` does.
5. Keep `CONFERENCE_PROVIDER_MODE=mock` green with no API keys and no `CONFERENCE_GATEWAY_*` variables.

## House rules

- Do not commit `.env`, `config.yaml`, `sessions/`, or `logs/`. Examples belong in `.env.example` and `config.example.yaml`, and they use documentation host names only.
- New text files are LF. The YOM design-system files under `src/conference_engine/web/static/yom-ds/` are hash-pinned. If you change one, update the matching digest in [the vendored manifest](src/conference_engine/web/static/yom-ds/yom-ds.json). `tests/test_yom_ds.py` will fail if you forget.
- The `[dev]` extra includes Playwright, but Chromium is a separate optional download (`python -m playwright install chromium`). `tests/test_playwright_round.py` skips when the package or Chromium is missing. The separate appearance sweep runs only when `CC_PLAYWRIGHT_PY` points at an interpreter with Playwright and its browser installed. Do not add Playwright to the runtime dependencies.
- An exported tree should stay free of test artifacts: use `PYTHONDONTWRITEBYTECODE=1 pytest -q -p no:cacheprovider` (PowerShell: set `$env:PYTHONDONTWRITEBYTECODE="1"`, then run pytest with the same flags). Keep virtualenvs outside an export you intend to publish.
- `sessions/` and resource logs are gitignored, but `logs/minutes/` is not. Review generated minutes and exclude private output before staging any files.
- UI changes should keep a working form when JavaScript is off. HTMX is an enhancement.
- Anonymity and redaction changes need a test that shows the supervisor still sees the original and the panel does not.
- Gateway wire changes need a test, and an update to `docs/GATEWAY-SERVICE-CONTRACT.md` if the bytes on the wire change. The published test vector is how another implementation checks itself.

## Licence

By contributing, you agree that your contribution is licensed under the Apache License, Version 2.0, the same as the rest of this repository. Do not add a dependency whose licence is incompatible with Apache-2.0 (GPL or AGPL, for example) without opening an issue first.

The YOM names and logos are brand marks of Nikita Yu. A pull request that redraws them needs an explicit note in the description.

## Security reports

Use the process in [SECURITY.md](SECURITY.md). Do not attach live tokens to a public pull request.
