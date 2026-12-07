"""D16 Dispatcher hook — stub interface (C4 condition, Phase 2).

This module defines the clean internal interface where the D16 dispatcher
could later inject/reformat prompts before they enter the Conference engine.

Implementation is deferred. The hook is a passthrough in this preview. The engine calls
`prepare_prompt()` at intake; today it is a passthrough. When the dispatcher
lands, it will:
  1. Send raw prompt to a cheap model for cleanup (typos, structure, terminology).
  2. Return the reformatted version for supervisor one-tap approval.
  3. Trivial passthroughs auto-relay (QWN ergonomics rule).

Until then: identity function, no side effects.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class PromptPreparation:
    """Result of the D16 reformat-approve loop (stub)."""

    original: str
    prepared: str
    was_reformatted: bool = False
    approved: bool = True  # stub always auto-approves


async def prepare_prompt(
    raw_prompt: str,
    *,
    session_id: Optional[str] = None,
) -> PromptPreparation:
    """Prepare a prompt for the Conference engine.

    TODO (Phase 5 / D16): wire the reformat-approve loop here.
    - Call a cheap model to clean up the raw prompt.
    - If the rewrite is non-trivial, surface it for supervisor approval.
    - Trivial passthroughs auto-relay.
    - Return PromptPreparation with was_reformatted=True when rewritten.

    Current behavior: identity passthrough (no LLM call, no approval needed).
    """
    return PromptPreparation(
        original=raw_prompt,
        prepared=raw_prompt,
        was_reformatted=False,
        approved=True,
    )
