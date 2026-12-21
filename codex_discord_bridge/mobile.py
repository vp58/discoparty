"""Mobile Discord presentation. Operates on scrubbed prose, not attachment markers."""
from __future__ import annotations

import re


STYLE = (
    "Write for Discord on a phone. Lead with the answer. Use short paragraphs, "
    "simple bullets, and occasional short bold headings. No Markdown tables, pipe "
    "columns, ASCII dividers, decorative symbols, or wiki-style brackets. Compare "
    "items in a list with labels and values instead. Preserve required links, "
    "file markers, code, and exact drafts; put literal table syntax in a fenced "
    "code block only when the user needs it verbatim. "
)

_TOKENS = re.compile(r"\\.|`+|\|")


def _row(line: str) -> list[str]:
    """Split table cells without splitting inline code or escaped pipes."""
    stripped = line.strip()
    if "|" not in stripped or line.startswith(("    ", "\t")) or stripped.startswith(">"):
        return []
    cells: list[str] = []
    start = 1 if stripped.startswith("|") else 0
    ticks = 0
    for match in _TOKENS.finditer(stripped, start):
        token = match[0]
        if token.startswith("`"):
            if not ticks:
                ticks = len(token)
            elif ticks == len(token):
                ticks = 0
        elif token == "|" and not ticks:
            cells.append(stripped[start:match.start()].strip())
            start = match.end()
    if start < len(stripped):
        cells.append(stripped[start:].strip())
    return cells if not ticks and len(cells) >= 2 else []


def _bold(text: str) -> str:
    return text if "**" in text else f"**{text}**"


def _list(headers: list[str], rows: list[list[str]]):
    if len(headers) == 2:
        if any(headers):
            yield _bold(" / ".join(h for h in headers if h))
        for label, value in rows:
            yield f"- {_bold(label or 'Unspecified')}: {value or '-'}"
    else:
        for index, row in enumerate(rows):
            if index:
                yield ""
            label = row[0] or "Unspecified"
            yield _bold(f"{headers[0]}: {label}" if headers[0] else label)
            for field, value in zip(headers[1:], row[1:]):
                yield f"- {field or 'Value'}: {value or '-'}"


def mobile_lists(text: str) -> str:
    """Convert Markdown pipe tables to phone-friendly bold bullet lists."""
    if "|" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    fence: str | None = None
    while i < len(lines):
        line = lines[i]
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker or fence:
            if not fence:
                fence = marker[1]
            elif marker and marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = None
            out.append(line)
            i += 1
            continue
        if i + 2 < len(lines) and "|" in line and "-" in lines[i + 1]:
            headers = _row(line)
            rule = _row(lines[i + 1])
            if (
                headers
                and len(headers) == len(rule)
                and sum(map(len, headers)) <= 300
                and all(re.fullmatch(r":?-{3,}:?", cell) for cell in rule)
            ):
                j = i + 2
                rows: list[list[str]] = []
                while j < len(lines):
                    cells = _row(lines[j])
                    if len(cells) != len(headers):
                        break
                    rows.append(cells)
                    j += 1
                if rows:
                    out.extend(_list(headers, rows))
                    i = j
                    continue
        out.append(line)
        i += 1
    return "\n".join(out)
