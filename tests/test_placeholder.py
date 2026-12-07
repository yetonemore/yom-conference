"""Phase 0 placeholder — proves pytest + package import path."""

from conference_engine import __version__


def test_package_version():
    assert __version__ == "0.1.0"


def test_placeholder_round_cap_policy():
    """Document D4-ish default until config loader lands in Phase 1."""
    max_rounds = 10
    max_experts = 5
    assert max_rounds >= 1
    assert 1 <= max_experts <= 5
