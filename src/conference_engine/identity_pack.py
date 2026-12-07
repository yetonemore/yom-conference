"""Optional identity packs: extra strip patterns loaded from data files.

The engine ships with no pack enabled. A pack is a YAML file under
``identity_packs/``. It may list leading-line token patterns and a set of
header field groups. Nothing in this module names a particular installation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

_PACK_DIR = Path(__file__).resolve().parent / "identity_packs"
_PACK_NAME = re.compile(r"[A-Za-z0-9_-]+")


class UnknownIdentityPack(ValueError):
    """The config names a pack that is not installed."""


@dataclass(frozen=True)
class IdentityPack:
    id: str
    token_patterns: tuple[str, ...]
    field_groups: tuple[tuple[str, ...], ...]
    min_fields: int
    dense_fields: int


def load_packs(names: list[str] | None) -> list[IdentityPack]:
    """Load the named packs in order. An empty list loads nothing."""
    packs: list[IdentityPack] = []
    for name in names or []:
        packs.append(load_pack(str(name)))
    return packs


def load_pack(name: str) -> IdentityPack:
    if not _PACK_NAME.fullmatch(name or ""):
        raise UnknownIdentityPack(f"Unknown identity pack {name!r}.")
    path = _PACK_DIR / f"{name}.yaml"
    if not path.is_file():
        raise UnknownIdentityPack(f"Unknown identity pack {name!r}.")
    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    header = raw.get("header") or {}
    groups = []
    for group in header.get("fields") or []:
        if isinstance(group, str):
            groups.append((group,))
        elif isinstance(group, list):
            groups.append(tuple(str(item) for item in group if str(item).strip()))
    tokens = tuple(str(item) for item in (raw.get("token_patterns") or []) if str(item).strip())
    return IdentityPack(
        id=str(raw.get("id") or name),
        token_patterns=tokens,
        field_groups=tuple(groups),
        min_fields=int(header.get("min_fields") or 4),
        dense_fields=int(header.get("dense_fields") or 6),
    )


def header_block_length(lines: list[str], pack: IdentityPack) -> int:
    """Leading lines that match this pack's header shape, or 0.

    Blank lines in front of the block are included. A block counts only when
    enough of the pack's field groups appear in order, or one line carries a
    dense paste of many of those fields. Field names come from the pack.
    """
    groups = pack.field_groups
    if not groups:
        return 0
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    index = start
    last = -1
    consumed = start
    distinct = 0
    dense = False
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            nxt = index + 1
            if nxt >= len(lines):
                break
            nxt_field = _startswith_field(lines[nxt], groups)
            nxt_dense = _dense_field_count(lines[nxt], groups) >= pack.dense_fields
            if nxt_dense or (nxt_field is not None and nxt_field > last):
                index += 1
                continue
            break
        if _dense_field_count(line, groups) >= pack.dense_fields:
            dense = True
            consumed = index + 1
            index += 1
            last = len(groups)
            continue
        field = _startswith_field(line, groups)
        if field is None or field <= last:
            break
        distinct += 1
        last = field
        consumed = index + 1
        index += 1
    if dense or distinct >= pack.min_fields:
        return consumed
    return 0


def _startswith_field(line: str, groups: tuple[tuple[str, ...], ...]) -> int | None:
    low = line.strip().lower()
    if not low:
        return None
    for index, keys in enumerate(groups):
        for key in keys:
            if low.startswith(key.lower() + ":") or low.startswith(key.lower() + " |"):
                return index
    return None


def _dense_field_count(line: str, groups: tuple[tuple[str, ...], ...]) -> int:
    low = line.strip().lower()
    if not low:
        return 0
    found = 0
    for keys in groups:
        if any((key.lower() + ":") in low or (key.lower() + " |") in low for key in keys):
            found += 1
    return found
