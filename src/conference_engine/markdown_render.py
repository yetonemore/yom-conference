"""Safe Markdown renderer for expert takes (Slice B §1).

Pure stdlib + markupsafe. A linear-time line parser — no backtracking
regexes over untrusted text (ReDoS is a refusal, not a risk). The contract:

  * ``html.escape(text, quote=True)`` happens FIRST. Inline formatting is
    applied only to already-escaped prose, never inside code spans/blocks.
  * Inline code is protected before any other inline rule runs.
  * Links allow http/https only. javascript:, data:, vbscript:, protocol-
    relative ``//`` and every other scheme stay escaped plain text.
  * Headings map to h4..h6 so the page's h1/h2/h3 hierarchy survives.
  * Every copyable segment carries its own ``⧉ Copy`` button whose
    ``data-copy-text`` is the escaped RAW markdown of that segment.

``render_markdown_safe`` returns ``markupsafe.Markup`` and is registered as
the Jinja filter ``render_md`` in ``web/app.py``.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from markupsafe import Markup

__all__ = [
    "MarkdownSegment",
    "parse_markdown_segments",
    "render_markdown_safe",
]


@dataclass
class MarkdownSegment:
    kind: str
    raw_markdown: str
    html: str


# --- block-level patterns (all linear: no nested quantifiers) ---------------

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)$")
_HR_RE = re.compile(r"^ {0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_UL_RE = re.compile(r"^ {0,3}[-*+][ \t]+(.*)$")
_OL_RE = re.compile(r"^ {0,3}\d{1,9}[.)][ \t]+(.*)$")
_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_TABLE_SEP_RE = re.compile(r"^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*$")
_LANG_RE = re.compile(r"[A-Za-z0-9_+-]{1,32}")

# Inline rules run on ESCAPED prose only.
# Exclude brackets and parens from URL so repeated "[a](" never backtracks (SB-02).
_LINK_RE = re.compile(r"\[([^\]\[]*)\]\(([^()\[\]\s]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"\*([^*]+)\*")
_CODE_RUN_RE = re.compile(r"`+")

_COPY_LABELS = {
    "paragraph": "paragraph",
    "list": "list",
    "code_block": "code block",
    "table": "table",
    "blockquote": "blockquote",
}


def _strip_closing_hashes(title: str) -> str:
    """Strip ATX optional closing hashes (e.g. '## Title ##') in O(1)."""
    without_hashes = title.rstrip("#")
    if without_hashes != title and (not without_hashes or without_hashes[-1] in " \t"):
        return without_hashes.rstrip(" \t")
    return title


def _format_emphasis(escaped: str) -> str:
    """Bold and italic on plain escaped prose (never over HTML tags)."""
    out = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    out = _ITALIC_RE.sub(r"<em>\1</em>", out)
    return out


def _inline_prose(escaped: str) -> str:
    """Links, bold, and italic on already-escaped prose. No code formatting.

    Links are isolated before emphasis runs so ``*`` inside an ``href`` or
    across two link texts never corrupts HTML attributes or tag nesting (SB-07).
    """
    pieces: list[str] = []
    pos = 0
    for match in _LINK_RE.finditer(escaped):
        text, url = match.group(1), match.group(2)
        lowered = url.lower()
        # The url is already html-escaped; scheme prefixes are unaffected by
        # escaping. Anything not explicitly http(s) stays plain text.
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            continue
        if any(ch in url for ch in ("\x00", "\n", "\r", "\t")):
            continue
        pieces.append(_format_emphasis(escaped[pos:match.start()]))
        pieces.append(
            f'<a href="{url}" target="_blank" rel="noopener noreferrer">'
            f"{_format_emphasis(text)}</a>"
        )
        pos = match.end()
    pieces.append(_format_emphasis(escaped[pos:]))
    return "".join(pieces)


def _inline(escaped: str) -> str:
    """Protect inline code spans first, then format the prose between them.

    ``next_same[i]`` is the next backtick run of identical length — computed
    in one backward pass so span matching stays linear even on adversarial
    input with thousands of unmatched runs.
    """
    runs = list(_CODE_RUN_RE.finditer(escaped))
    next_same: list[int] = [-1] * len(runs)
    last_by_len: dict[int, int] = {}
    for idx in range(len(runs) - 1, -1, -1):
        length = len(runs[idx].group(0))
        next_same[idx] = last_by_len.get(length, -1)
        last_by_len[length] = idx

    pieces: list[str] = []
    pos = 0
    i = 0
    while i < len(runs):
        opener = runs[i]
        j = next_same[i]
        if j == -1:
            i += 1
            continue
        closer = runs[j]
        pieces.append(_inline_prose(escaped[pos:opener.start()]))
        code = escaped[opener.end():closer.start()]
        # CommonMark strips one leading+trailing space when both are present.
        if len(code) >= 2 and code.startswith(" ") and code.endswith(" ") and code.strip():
            code = code[1:-1]
        pieces.append(f"<code>{code}</code>")
        pos = closer.end()
        i = j + 1
    pieces.append(_inline_prose(escaped[pos:]))
    return "".join(pieces)


def _fmt(text: str) -> str:
    return _inline(html.escape(text, quote=True))


def _split_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_start(lines: list[str], i: int) -> bool:
    return (
        "|" in lines[i]
        and i + 1 < len(lines)
        and _TABLE_SEP_RE.match(lines[i + 1]) is not None
    )


def _render_table(header: list[str], aligns: list[str], rows: list[list[str]]) -> str:
    def cell_tag(align: str) -> str:
        return {"left": ' style="text-align:left"', "right": ' style="text-align:right"',
                "center": ' style="text-align:center"'}.get(align, "")

    parts = ['<div class="md-table-wrap"><table><thead><tr>']
    for idx, cell in enumerate(header):
        align = aligns[idx] if idx < len(aligns) else ""
        parts.append(f"<th{cell_tag(align)}>{_fmt(cell)}</th>")
    parts.append("</tr></thead><tbody>")
    for row in rows:
        parts.append("<tr>")
        for idx in range(len(header)):
            cell = row[idx] if idx < len(row) else ""
            align = aligns[idx] if idx < len(aligns) else ""
            parts.append(f"<td{cell_tag(align)}>{_fmt(cell)}</td>")
        parts.append("</tr>")
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _aligns_from_sep(line: str) -> list[str]:
    aligns = []
    for cell in _split_row(line):
        left, right = cell.startswith(":"), cell.endswith(":")
        aligns.append("center" if left and right else "left" if left else "right" if right else "")
    return aligns


def parse_markdown_segments(text: str) -> list[MarkdownSegment]:
    """Split markdown into typed segments. Linear in the input length."""
    if not text:
        return []
    # Normalize CRLF / CR from browser textareas before block regexes run (SB-08).
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    segments: list[MarkdownSegment] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            lang_raw = fence.group(2).strip()
            lang = _LANG_RE.fullmatch(lang_raw.split()[0]) if lang_raw else None
            body: list[str] = []
            j = i + 1
            while j < n:
                close = _FENCE_RE.match(lines[j])
                if close and close.group(1)[0] == marker[0] and len(close.group(1)) >= len(marker) and not close.group(2).strip():
                    break
                body.append(lines[j])
                j += 1
            raw = "\n".join(lines[i:min(j + 1, n)])
            cls = f' class="language-{lang.group(0)}"' if lang else ""
            code_html = f"<pre><code{cls}>{html.escape(chr(10).join(body), quote=True)}</code></pre>"
            segments.append(MarkdownSegment("code_block", raw, code_html))
            i = j + 1
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = min(6, len(heading.group(1)) + 3)
            title = _strip_closing_hashes(heading.group(2).strip())
            inner = _fmt(title.strip())
            segments.append(MarkdownSegment("heading", line, f"<h{level}>{inner}</h{level}>"))
            i += 1
            continue

        if _HR_RE.match(line):
            segments.append(MarkdownSegment("hr", line, "<hr>"))
            i += 1
            continue

        if _is_table_start(lines, i):
            header = _split_row(line)
            aligns = _aligns_from_sep(lines[i + 1])
            rows: list[list[str]] = []
            j = i + 2
            while j < n and "|" in lines[j] and lines[j].strip():
                rows.append(_split_row(lines[j]))
                j += 1
            raw = "\n".join(lines[i:j])
            segments.append(MarkdownSegment("table", raw, _render_table(header, aligns, rows)))
            i = j
            continue

        if _QUOTE_RE.match(line):
            quoted: list[str] = []
            j = i
            while j < n:
                q = _QUOTE_RE.match(lines[j])
                if q:
                    quoted.append(q.group(1))
                    j += 1
                elif lines[j].strip() and quoted:
                    quoted.append(lines[j].strip())  # lazy continuation
                    j += 1
                else:
                    break
            raw = "\n".join(lines[i:j])
            inner = "<br>".join(_fmt(part) for part in quoted)
            segments.append(MarkdownSegment("blockquote", raw, f"<blockquote><p>{inner}</p></blockquote>"))
            i = j
            continue

        ul = _UL_RE.match(line)
        ol = _OL_RE.match(line)
        if ul or ol:
            ordered = ol is not None
            pattern = _OL_RE if ordered else _UL_RE
            items: list[str] = []
            j = i
            while j < n:
                m = pattern.match(lines[j])
                if m:
                    items.append(m.group(1))
                    j += 1
                elif lines[j].startswith(("  ", "\t")) and lines[j].strip() and items:
                    items[-1] += " " + lines[j].strip()  # continuation line
                    j += 1
                else:
                    break
            raw = "\n".join(lines[i:j])
            tag = "ol" if ordered else "ul"
            body_html = "".join(f"<li>{_fmt(item)}</li>" for item in items)
            segments.append(MarkdownSegment("list", raw, f"<{tag}>{body_html}</{tag}>"))
            i = j
            continue

        # Paragraph: run until a blank line or the start of another block.
        j = i
        para: list[str] = []
        while j < n and lines[j].strip():
            if j > i and (
                _HEADING_RE.match(lines[j]) or _HR_RE.match(lines[j])
                or _FENCE_RE.match(lines[j]) or _UL_RE.match(lines[j])
                or _OL_RE.match(lines[j]) or _QUOTE_RE.match(lines[j])
                or _is_table_start(lines, j)
            ):
                break
            para.append(lines[j].strip())
            j += 1
        raw = "\n".join(lines[i:j])
        segments.append(MarkdownSegment("paragraph", raw, f"<p>{_fmt(' '.join(para))}</p>"))
        i = j
    return segments


def _wrap_segment(seg: MarkdownSegment) -> str:
    if seg.kind not in _COPY_LABELS:
        return seg.html
    label = _COPY_LABELS[seg.kind]
    escaped_raw = html.escape(seg.raw_markdown, quote=True)
    return (
        f'<div class="md-seg md-seg-{seg.kind}">'
        f"{seg.html}"
        f'<div class="md-seg-actions">'
        f'<button type="button" class="seg-copy-btn" data-copy-text="{escaped_raw}" '
        f'aria-label="Copy {label}">⧉ Copy</button>'
        f"</div></div>"
    )


def render_markdown_safe(text: str) -> Markup:
    """Render untrusted markdown to safe HTML. Never raises on bad input."""
    if not text:
        return Markup("")
    segments = parse_markdown_segments(text)
    return Markup("\n".join(_wrap_segment(seg) for seg in segments))
