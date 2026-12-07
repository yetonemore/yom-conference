"""Harness-neutral anonymity for one seat's answer.

The room preamble is only the working rules. When anonymity is on, the
panel copy peels this seat's own signature lines and replaces this seat's
own names, as whole words, with "Expert N". Names come from the display
name, the model id and the surface id. A Gateway listing fills those same
fields when the seat record is thin. Other seats' names are left as written.
Vendor names are not own names.

Extra strip patterns live in optional identity packs. None are enabled
unless the installation names them.
"""

from __future__ import annotations

import re
import secrets
from typing import Optional

from conference_engine.identity_pack import IdentityPack, header_block_length
from conference_engine.models import Expert

# Words that are not a participant's name. A token shorter than 3 letters
# is skipped as well. A full phrase is still kept when it has a real name in it.
_GENERIC = frozenset({
    "the", "and", "for", "you", "are", "was", "were", "this", "that", "with",
    "from", "have", "has", "not", "but", "can", "all", "any", "seat", "expert",
    "model", "assistant", "bot", "chat", "text", "answer", "response", "panel",
    "room", "user", "system", "none", "null", "true", "false", "yes", "via",
    "per", "its", "who", "what", "when", "how", "why", "new", "old", "use",
    "using", "one", "two", "also", "just", "only", "into", "over", "than",
    "then", "them", "they", "their", "out", "off", "about", "here", "there",
    "our", "your", "his", "her", "she", "him", "may", "let", "got", "get",
    "api", "http", "https", "com", "www", "json", "mock", "test", "local",
    "default", "code", "max", "pro", "mini", "preview", "high", "low",
    "medium",
})

_VERSION_RE = re.compile(r"^(?:v?\d+(?:\.\d+)*[a-z]?)$", re.IGNORECASE)
_QUOTE_RE = re.compile(r"^(?:>[ \t]*)+")
_DASH_RE = re.compile(r"^(?:—|–|-)\s*")
# One run of emphasis or code markers, any mix, any length: * _ ` ~
_MARK = r"[*_`~]"
_COLON_TAIL_RE = re.compile(r"\s*:\s*$")


def room_preamble_lines() -> list[str]:
    """Working rules every seat receives. The same lines in either mode."""
    return [
        "This is a moderated brainstorm.",
        "Answer in plain text only. Do not use tools, files, commands, or messages.",
    ]


def names_for_seat(expert: Optional[Expert], listing=None) -> list[str]:
    """Own-name list for one seat. Empty when the seat is unknown.

    Display name (and the alias, when it differs), model id and surface id.
    Vendor names are not included. A Gateway listing supplies the same three
    fields when the seat record does not carry them.
    """
    if expert is None:
        return []
    raw: list[str] = []
    display = (expert.display_name or "").strip()
    if display:
        raw.append(display)
    alias = (expert.alias or "").strip()
    if alias and alias != display:
        raw.append(alias)
    if expert.model and expert.model.strip():
        raw.append(expert.model.strip())
    options = expert.options or {}
    for key in ("model_id", "surface_id"):
        value = options.get(key)
        if isinstance(value, str) and value.strip():
            raw.append(value.strip())
    offer = _matching_offer(expert, listing)
    if offer is not None:
        for value in (
            getattr(offer, "label", ""),
            getattr(offer, "model_id", ""),
            getattr(offer, "surface_id", ""),
        ):
            if isinstance(value, str) and value.strip():
                raw.append(value.strip())
    return compile_names(raw)


def compile_names(raw_values: list[str]) -> list[str]:
    """Phrases redaction may match, longest first.

    A display name contributes the full phrase, that phrase with a trailing
    version token removed, and each of its words. A model id or a surface id
    is one token and is not split on ``/`` or ``-``, so a vendor prefix is
    not a name of its own. Tokens shorter than 3 letters, version-only
    tokens and generic words are not names on their own. A longer phrase
    that still contains a real name is kept.
    """
    found: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        phrase = " ".join(str(raw or "").split()).strip()
        if not phrase:
            continue
        words = phrase.split()
        _add_phrase(found, seen, phrase)
        if len(words) == 1:
            continue
        core = list(words)
        while len(core) > 1 and _VERSION_RE.match(core[-1]):
            core.pop()
        if len(core) != len(words):
            _add_phrase(found, seen, " ".join(core))
        for word in words:
            _add_phrase(found, seen, word)
    found.sort(key=len, reverse=True)
    return found


def redact_answer(
    text: str,
    *,
    names: list[str] | None = None,
    seat: int = 0,
    packs: list[IdentityPack] | None = None,
    other_names: list[str] | None = None,
    never_redact: list[str] | None = None,
) -> tuple[str, bool]:
    """Return ``(panel_copy, changed)``.

    ``changed`` is true when a signature, a pack pattern or an own name was
    removed. The caller keeps the original for the supervisor.

    ``never_redact`` phrases (product/brand names) are protected: they are
    masked before own-name replacement and never become ``Expert N``, and a
    line that is only such a phrase is not peeled as a signature.
    """
    if not text:
        return "", False
    own = list(names or [])
    pack_list = list(packs or [])
    protected_phrases = [
        " ".join(str(p).split()) for p in (never_redact or []) if str(p or "").strip()
    ]
    protected_low = {p.casefold() for p in protected_phrases}
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    removed: list[str] = []

    prefix_res = _prefix_patterns(own, pack_list)
    pack_tokens = [token for pack in pack_list for token in pack.token_patterns]
    lines, lead = _strip_leading(lines, prefix_res, own, pack_tokens, protected_low)
    removed.extend(lead)

    for pack in pack_list:
        length = header_block_length(lines, pack)
        if length:
            removed.extend(lines[:length])
            del lines[:length]
            break

    lines, trail = _strip_trailing(lines, own, pack_tokens, protected_low)
    removed.extend(trail)

    body = "\n".join(lines).strip()
    label = f"Expert {seat}"
    protected = [name for name in (other_names or []) if name.casefold() not in {n.casefold() for n in own}]
    protected = protected + protected_phrases
    body = _replace_own_names(body, own, label, protected)
    changed = bool(removed) or body != normalized.strip()
    return body, changed


def _add_phrase(found: list[str], seen: set[str], phrase: str) -> None:
    text = " ".join(phrase.split()).strip(" \t-—–")
    if not text:
        return
    words = text.split()
    if len(words) == 1:
        token = words[0]
        # A version token is not a name even when it contains a dot ("4.7").
        # A model id such as "xai/grok-4.7" does not match the version pattern.
        if len(token) < 3 or _VERSION_RE.match(token) or token.casefold() in _GENERIC:
            return
    else:
        if not any(_usable_word(word) for word in words):
            return
    key = text.casefold()
    if key in seen:
        return
    seen.add(key)
    found.append(text)


def _usable_word(word: str) -> bool:
    return len(word) >= 3 and word.casefold() not in _GENERIC and not _VERSION_RE.match(word)


def _matching_offer(expert: Expert, listing):
    if listing is None:
        return None
    offers = getattr(listing, "offers", None) or []
    options = expert.options or {}
    machine_id = str(options.get("machine_id") or "")
    surface_id = str(options.get("surface_id") or "")
    if not surface_id:
        return None
    for offer in offers:
        if getattr(offer, "surface_id", None) != surface_id:
            continue
        if machine_id and getattr(offer, "machine_id", None) not in ("", machine_id):
            continue
        return offer
    return None


def _prefix_patterns(names: list[str], packs: list[IdentityPack]) -> list[re.Pattern]:
    patterns: list[re.Pattern] = []
    seen: set[str] = set()
    ordered = sorted(names, key=len, reverse=True)
    tokens = [re.escape(name) for name in ordered]
    for pack in packs:
        tokens.extend(pack.token_patterns)
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        patterns.append(_colon_prefix(token))
    return patterns


def _colon_prefix(token: str) -> re.Pattern:
    """A line-start ``Name:``, with any emphasis run and a blockquote.

    A run is ``[*_`~]+``: those marks in any order and any length, with
    optional spaces around the run. The run may sit before the name, between
    the name and the colon, and after the colon. ``>`` may lead the line.
    Own-name tokens and identity-pack tokens share this pattern.
    """
    run = rf"(?:{_MARK}+[ \t]*)*"
    return re.compile(
        r"^(?:>[ \t]*)*[ \t]*"
        + run
        + token
        + r"[ \t]*"
        + run
        + r":[ \t]*"
        + run,
        re.IGNORECASE,
    )


def _unwrap_line(line: str) -> str:
    """Reduce a signature line to the bare token.

    Blockquote markers and a leading dash come off first. Each pass then
    drops one emphasis or code run from each end and a trailing colon, and
    the loop stops when the line stops changing. There is no pass cap, so
    ``***Name:***`` and ``* * * * * Name * * * * *`` both reduce to ``Name``.
    Own-name lines and identity-pack lines share this peel.
    """
    text = line.strip()
    text = _QUOTE_RE.sub("", text).strip()
    text = _DASH_RE.sub("", text).strip()
    edge = re.compile(rf"^[ \t]*{_MARK}+[ \t]*|[ \t]*{_MARK}+[ \t]*$")
    while True:
        peeled = edge.sub("", text).strip()
        peeled = _COLON_TAIL_RE.sub("", peeled).strip()
        peeled = _DASH_RE.sub("", peeled).strip()
        if peeled == text:
            return text
        text = peeled


def _only_name_line(line: str, names: list[str], pack_tokens: list[str],
                    protected_low: frozenset | set = frozenset()) -> bool:
    if not line.strip():
        return False
    bare = _unwrap_line(line)
    if not bare:
        return False
    low = bare.casefold()
    if low in protected_low:
        return False
    if any(low == name.casefold() for name in names):
        return True
    for token in pack_tokens:
        if re.fullmatch(token, bare, re.IGNORECASE):
            return True
    return False


def _prefix_is_protected(line: str, prefix_res: list[re.Pattern],
                         protected_low: frozenset | set) -> bool:
    """True when the line's signature prefix is itself a protected phrase."""
    if not protected_low:
        return False
    matched = _match_prefix(line, prefix_res)
    if matched is None:
        return False
    bare = _unwrap_line(line.lstrip()[: matched.end()])
    return bare.casefold() in protected_low


def _strip_leading(
    lines: list[str],
    prefix_res: list[re.Pattern],
    names: list[str],
    pack_tokens: list[str],
    protected_low: frozenset | set = frozenset(),
) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    while lines:
        if not lines[0].strip():
            nxt = next((i for i, line in enumerate(lines) if line.strip()), None)
            if nxt is None:
                break
            if (
                _only_name_line(lines[nxt], names, pack_tokens, protected_low)
                or (
                    _match_prefix(lines[nxt], prefix_res) is not None
                    and not _prefix_is_protected(lines[nxt], prefix_res, protected_low)
                )
            ):
                del lines[:nxt]
                continue
            break
        if _only_name_line(lines[0], names, pack_tokens, protected_low):
            removed.append(lines.pop(0))
            continue
        current = lines[0].lstrip()
        matched = _match_prefix(current, prefix_res)
        if matched is None:
            break
        if _unwrap_line(current[: matched.end()]).casefold() in protected_low:
            break
        rest = current[matched.end():]
        removed.append(current[: matched.end()].rstrip())
        if rest.strip():
            lines[0] = rest
            continue
        lines.pop(0)
    return lines, removed


def _strip_trailing(
    lines: list[str],
    names: list[str],
    pack_tokens: list[str],
    protected_low: frozenset | set = frozenset(),
) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    while lines:
        if not lines[-1].strip():
            prev = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), None)
            if prev is None or not _only_name_line(lines[prev], names, pack_tokens, protected_low):
                break
            lines.pop()
            continue
        if _only_name_line(lines[-1], names, pack_tokens, protected_low):
            removed.append(lines.pop())
            continue
        break
    return lines, removed


def _match_prefix(line: str, prefix_res: list[re.Pattern]):
    current = line.lstrip()
    for pattern in prefix_res:
        matched = pattern.match(current)
        if matched is not None:
            return matched
    return None


def _replace_own_names(
    text: str,
    names: list[str],
    label: str,
    other_names: list[str],
) -> str:
    """Replace each own name, case-insensitive, as a whole word or phrase.

    Longer names go first. Other seats' names are masked first so a shared
    word is not rewritten. There is no grammar pattern and no capitalised
    word guard.
    """
    if not text or not names:
        return text
    masked, holders = _mask_other_names(text, other_names)
    for name in sorted(names, key=len, reverse=True):
        pattern = re.compile(rf"(?i)(?<!\w){re.escape(name)}(?!\w)")
        masked = pattern.sub(label, masked)
    return _unmask(masked, holders)


def _mask_other_names(text: str, other_names: list[str]) -> tuple[str, dict[str, str]]:
    """Hold other seats' names behind collision-free tokens in ONE pass.

    A single alternation (longest first) means an already-masked span is never
    re-scanned, and a fresh per-call random token — verified absent from the
    text — means a literal ``\\x000\\x00`` in the answer cannot collide with a
    holder. Returns the masked text and a token→original map.
    """
    ordered = sorted({n for n in other_names if n}, key=len, reverse=True)
    if not ordered:
        return text, {}
    token = f"\x1e{secrets.token_hex(6)}:"
    while token in text:
        token = f"\x1e{secrets.token_hex(6)}:"
    pattern = re.compile(
        r"(?i)(?<!\w)(?:" + "|".join(re.escape(n) for n in ordered) + r")(?!\w)"
    )
    holders: dict[str, str] = {}

    def _hold(match: re.Match) -> str:
        key = f"{token}{len(holders)}\x1e"
        holders[key] = match.group(0)
        return key

    return pattern.sub(_hold, text), holders


def _unmask(text: str, holders: dict[str, str]) -> str:
    for key, original in holders.items():
        text = text.replace(key, original)
    return text
