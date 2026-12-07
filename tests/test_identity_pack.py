"""The optional identity pack is data. The default config never applies it."""

from __future__ import annotations

from pathlib import Path

from conference_engine.config import EngineConfig, load_config
from conference_engine.identity import redact_answer
from conference_engine.identity_pack import load_packs

_HEADER = """\
Executor: CLD
Model: Opus 5.5
Runtime / surface: Claude Code
Channel: direct
Machine: local
Access: files and repos
Acting seat: none
Started: 2026-11-13T00:00:00Z
Session/record id: CONF-1
Requested by/authority: Operator

The actual answer.
"""

_ROOT = Path(__file__).resolve().parents[1]


def test_default_config_never_applies_the_pack():
    assert EngineConfig().identity_packs == []
    bare = _ROOT / "config.example.yaml"
    loaded = load_config(str(bare))
    assert loaded.identity_packs == []
    kept, changed = redact_answer("GRK: the answer stays", names=[], packs=[])
    assert not changed
    assert kept == "GRK: the answer stays"
    kept, changed = redact_answer("GB/Reviewer: the answer stays", names=[], packs=[])
    assert kept == "GB/Reviewer: the answer stays"
    kept, changed = redact_answer(_HEADER, names=[], packs=[])
    assert "Executor:" in kept
    assert "The actual answer." in kept


def test_enabling_the_pack_strips_prefixes_and_the_header():
    packs = load_packs(["example_prefixes"])
    kept, changed = redact_answer("GRK: the answer", names=[], packs=packs)
    assert changed
    assert kept == "the answer"
    kept, changed = redact_answer("GB/Reviewer: the answer", names=[], packs=packs)
    assert kept == "the answer"
    kept, changed = redact_answer("\r\n**GRK:**\n\nthe answer", names=[], packs=packs)
    assert kept == "the answer"
    kept, changed = redact_answer(_HEADER, names=[], packs=packs)
    assert kept == "The actual answer."
    assert "Executor:" not in kept
    kept, changed = redact_answer("\r\n" + _HEADER, names=[], packs=packs)
    assert kept == "The actual answer."
    assert "Executor:" not in kept
    opinion = "Model: the key risk is latency versus cost"
    kept, changed = redact_answer(opinion, names=[], packs=packs)
    assert kept == opinion
    assert not changed


def test_config_can_name_the_pack(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text(
        "anonymity:\n  identity_packs: [example_prefixes]\n",
        encoding="utf-8",
    )
    loaded = load_config(str(target))
    assert loaded.identity_packs == ["example_prefixes"]
