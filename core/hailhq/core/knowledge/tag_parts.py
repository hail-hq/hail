"""What the tagging model reads of a file (``tagger``), from its decoded text.

No imports of Hail code: ``cut`` runs it in a child process with no
credentials.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

__all__ = ["FULL_PART_CHARS", "PART_CHARS", "tag_parts"]

# Characters of file text per model call: about the first 6 to 10 pages.
PART_CHARS = 24_000
# The whole-file search reads smaller parts, and at most this many column
# values per part, so even a part full of codes gets its whole answer
# (``ANSWER_TOKENS``).
FULL_PART_CHARS = 8_000
VALUES_PER_PART = 300
# Rows of each table sent as they are.
SAMPLE_ROWS = 20
# A column with at most this many different values sends them all.
SMALL_COLUMN = 20
# Otherwise its most common values, this many.
TOP_VALUES = 10
# "One per row": at least this many filled rows, and more than this share
# of their values differ.
ONE_PER_ROW_MIN_ROWS = 10
ONE_PER_ROW_SHARE = 0.9
# A cell is cut to this many characters in a summary.
CELL_CHARS = 100


def _cell(value: object) -> str:
    text = " ".join(str(value or "").split())
    return text[:CELL_CHARS]


def _prose(blocks: Iterable[dict]) -> str:
    lines: list[str] = []
    page = None
    for block in blocks:
        text = str(block.get("t") or "").strip()
        if not text:
            continue
        if block.get("p") is not None and block.get("p") != page:
            page = block.get("p")
            lines.append(f"[page {page}]")
        lines.append(f"# {text}" if block.get("h") else text)
    return "\n".join(lines)


def _split(text: str, size: int) -> list[str]:
    """``text`` in parts of at most ``size`` characters, on line ends where
    a line fits."""
    parts: list[str] = []
    current: list[str] = []
    length = 0
    for line in text.split("\n"):
        while len(line) > size:
            if current:
                parts.append("\n".join(current))
                current, length = [], 0
            parts.append(line[:size])
            line = line[size:]
        if length + len(line) + 1 > size and current:
            parts.append("\n".join(current))
            current, length = [], 0
        current.append(line)
        length += len(line) + 1
    if current and any(current):
        parts.append("\n".join(current))
    return parts


def _one_per_row(filled: int, distinct: int) -> bool:
    return filled >= ONE_PER_ROW_MIN_ROWS and distinct > ONE_PER_ROW_SHARE * filled


def _table(table: dict, *, full: bool) -> tuple[str, list[tuple[str, str, list]]]:
    """A table's summary, and for the whole-file search the columns whose
    values the summary cut: (sheet, column, values with counts)."""
    rows = table.get("rows") or []
    header = list(table.get("header") or [])
    width = max([len(header), *(len(r.get("c") or []) for r in rows)])
    names = [
        _cell(header[i]) if i < len(header) and header[i] else f"Column {i + 1}"
        for i in range(width)
    ]
    counts = [Counter() for _ in range(width)]
    for row in rows:
        for i, value in enumerate(row.get("c") or []):
            text = _cell(value)
            if text:
                counts[i][text] += 1
    hidden = {
        i for i in range(width) if _one_per_row(sum(counts[i].values()), len(counts[i]))
    }
    sheet = _cell(table.get("name")) or "Table"
    lines = [f"Sheet: {sheet}", "Columns: " + " | ".join(names), "First rows:"]
    for row in rows[:SAMPLE_ROWS]:
        cells = list(row.get("c") or [])
        lines.append(
            " | ".join(
                "..." if i in hidden else _cell(cells[i]) if i < len(cells) else ""
                for i in range(width)
            )
        )
    lines.append("Column values:")
    rest: list[tuple[str, str, list]] = []
    for i, name in enumerate(names):
        filled, distinct = sum(counts[i].values()), len(counts[i])
        if not filled:
            continue
        if i in hidden:
            lines.append(
                f"- {name}: different on almost every row ({distinct} values "
                f"in {filled} rows); not tags"
            )
            continue
        common = counts[i].most_common()
        shown = common if distinct <= SMALL_COLUMN else common[:TOP_VALUES]
        values = ", ".join(f"{v} ({n})" for v, n in shown)
        more = "" if distinct <= SMALL_COLUMN else f"; {distinct} different values"
        lines.append(f"- {name}: {values}{more}")
        if full and distinct > SMALL_COLUMN:
            rest.append((sheet, name, common[TOP_VALUES:]))
    return "\n".join(lines), rest


def tag_parts(name: str, decoded: dict, *, full: bool = False) -> list[str]:
    """The text of each model call for a decoded file (``decode``): one
    part for the worker, every part for the whole-file search. Empty when
    the file has no text."""
    lead = f"File name: {_cell(name)}"
    room = (FULL_PART_CHARS if full else PART_CHARS) - len(lead) - 1
    if "tables" in decoded:
        summaries: list[str] = []
        rest: list[tuple[str, str, list]] = []
        for table in decoded.get("tables") or []:
            summary, cut = _table(table, full=full)
            summaries.append(summary)
            rest.extend(cut)
        texts = _split("\n\n".join(summaries), room)
        if not full:
            texts = texts[:1]
        for sheet, column, values in rest:
            head = f"Sheet: {sheet}\nMore values of column {column}:"
            for start in range(0, len(values), VALUES_PER_PART):
                body = "\n".join(
                    f"{v} ({n})" for v, n in values[start : start + VALUES_PER_PART]
                )
                texts.extend(
                    f"{head}\n{part}" for part in _split(body, room - len(head) - 1)
                )
    else:
        texts = _split(_prose(decoded.get("blocks") or []), room)
        if not full:
            texts = texts[:1]
    return [f"{lead}\n{text}" for text in texts if text.strip()]
