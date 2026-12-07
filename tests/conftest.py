"""Suite-wide guards. No provider and no live Gateway."""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _no_live_providers(monkeypatch):
    for key in list(os.environ):
        if key.endswith("_API_KEY") or key == "ANTHROPIC_BASE_URL":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("CONFERENCE_GATEWAY_URL", raising=False)
    monkeypatch.delenv("CONFERENCE_GATEWAY_TOKEN", raising=False)
