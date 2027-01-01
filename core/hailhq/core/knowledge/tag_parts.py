"""What the tagging model reads of a file (``tagger``), from its decoded text.

No imports of Hail code: ``cut`` runs it in a child process with no
credentials.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

__all__ = ["FULL_PART_CHARS", "PART_CHARS", "TooManyValues", "tag_parts"]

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
# At most this many different values of a file are kept in memory. Past it,
# the columns that differ on almost every row (serials) are let go first. One
# whose values come again later is then counted by reading the rows again.
MAX_VALUES = 500_000
# A column keeps this many whatever the others hold, so a short one (brands)
# is whole even when its values come late in a long file.
COLUMN_VALUES = 1_000
# Past its room, a column's different values are counted by the marks their
# hashes leave in this many bits: close to exact up to a few million.
_MARKS = 1 << 20


class TooManyValues(Exception):
    """A whole-file search would miss values: too many are different."""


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


class _Column:
    """A column's different values, and how many times each comes."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.filled = 0
        # Let go: how many values it had by then.
        self.dropped = 0
        # Set once a value is not kept: a mark for each different one.
        self._marks: bytearray | None = None
        self._marked = 0

    @property
    def missed(self) -> bool:
        """Some of its values are not in ``counts``."""
        return self._marks is not None

    def _mark(self, text: str) -> None:
        byte, bit = divmod(hash(text) % _MARKS, 8)
        if not self._marks[byte] >> bit & 1:
            self._marks[byte] |= 1 << bit
            self._marked += 1

    def _start_marks(self) -> None:
        self._marks = bytearray(_MARKS // 8)
        for text in self.counts:
            self._mark(text)

    def miss(self, text: str) -> None:
        """Counts a value with no room to keep it."""
        if self._marks is None:
            self._start_marks()
        self._mark(text)

    def distinct(self) -> int:
        """How many different values: close to exact when some are missed."""
        if self._marks is None:
            return self.dropped or len(self.counts)
        free = max(1, _MARKS - self._marked)
        return round(_MARKS * math.log(_MARKS / free))

    def one_per_row(self) -> bool:
        return _one_per_row(self.filled, self.distinct())

    def let_go(self) -> None:
        """Keeps only how many values there are."""
        self.dropped = self.dropped or len(self.counts)
        self.counts = {}

    def drop(self) -> int:
        """Lets its values go while more come, and says how many."""
        if self._marks is None:
            self._start_marks()
        self.let_go()
        return self.dropped

    def start_again(self) -> None:
        """Ready to keep every value of a second read."""
        self.counts = {}
        self.dropped = 0
        self._marks = None


def _columns(rows: Iterable[dict], room: int) -> tuple[list[_Column], list[list]]:
    """The values of each column, at most ``room`` in all, and the first
    rows' cells. A column keeps its first ``COLUMN_VALUES`` past that room too.
    Each row is let go once counted."""
    columns: list[_Column] = []
    first: list[list] = []
    kept = 0
    may_drop = True
    for row in rows:
        cells = list(row.get("c") or [])
        if len(first) < SAMPLE_ROWS:
            first.append(cells)
        while len(columns) < len(cells):
            columns.append(_Column())
        for column, value in zip(columns, cells):
            text = _cell(value)
            if not text:
                continue
            column.filled += 1
            if text in column.counts:
                column.counts[text] += 1
                continue
            if column.missed:
                column.miss(text)
                continue
            if kept >= room and may_drop:
                freed = sum(
                    c.drop()
                    for c in columns
                    if len(c.counts) > COLUMN_VALUES and c.one_per_row()
                )
                kept -= freed
                may_drop = freed > 0
            if column.missed or (kept >= room and len(column.counts) >= COLUMN_VALUES):
                column.miss(text)
                continue
            column.counts[text] = 1
            kept += 1
    return columns, first


def _read_again(columns: list[_Column], rows: Iterable[dict], room: int) -> None:
    """Counts the columns with missed values again, in the room the one per
    row columns leave: those with the fewest values first, as many as fit."""
    missed: list[tuple[int, int]] = []
    for i, column in enumerate(columns):
        if column.one_per_row():
            column.let_go()
        elif column.missed:
            missed.append((column.distinct(), i))
        else:
            room -= len(column.counts)
    again: list[tuple[int, dict[str, int]]] = []
    for distinct, i in sorted(missed):
        if distinct > room:
            break
        room -= distinct
        columns[i].start_again()
        again.append((i, columns[i].counts))
    if not again:
        return
    for row in rows:
        cells = row.get("c") or []
        for i, counts in again:
            text = _cell(cells[i]) if i < len(cells) else ""
            if text:
                counts[text] = counts.get(text, 0) + 1


def _table(
    table: dict, *, full: bool, room: int
) -> tuple[str, list[tuple[str, str, list]]]:
    """A table's summary, and for the whole-file search the columns whose
    values the summary cut: (sheet, column, values with counts)."""
    rows = table.get("rows") or []
    columns, first = _columns(rows, room)
    if any(column.missed for column in columns):
        _read_again(columns, rows, room)
    header = list(table.get("header") or [])
    width = max(len(header), len(columns))
    columns += [_Column() for _ in range(width - len(columns))]
    names = [
        _cell(header[i]) if i < len(header) and header[i] else f"Column {i + 1}"
        for i in range(width)
    ]
    hidden = {i for i, column in enumerate(columns) if column.one_per_row()}
    sheet = _cell(table.get("name")) or "Table"
    lines = [f"Sheet: {sheet}", "Columns: " + " | ".join(names), "First rows:"]
    for cells in first:
        lines.append(
            " | ".join(
                "..." if i in hidden else _cell(cells[i]) if i < len(cells) else ""
                for i in range(width)
            )
        )
    lines.append("Column values:")
    rest: list[tuple[str, str, list]] = []
    for i, (name, column) in enumerate(zip(names, columns)):
        filled = column.filled
        distinct = column.dropped or len(column.counts)
        more_than = "more than " if column.missed else ""
        if not filled:
            continue
        if i in hidden:
            lines.append(
                f"- {name}: different on almost every row ({more_than}{distinct} values "
                f"in {filled} rows); not tags"
            )
            continue
        if full and column.missed:
            raise TooManyValues
        if column.dropped:
            # It looked like one per row at first, then its values came again.
            lines.append(f"- {name}: {more_than}{distinct} different values")
            continue
        # The most common first; those as common stay in the file's order.
        common = sorted(column.counts.items(), key=lambda v: -v[1])
        shown = common if distinct <= SMALL_COLUMN else common[:TOP_VALUES]
        values = ", ".join(f"{v} ({n})" for v, n in shown)
        more = (
            ""
            if distinct <= SMALL_COLUMN
            else f"; {more_than}{distinct} different values"
        )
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
        room_for_values = MAX_VALUES
        for table in decoded.get("tables") or []:
            summary, cut = _table(table, full=full, room=room_for_values)
            room_for_values -= sum(len(values) for _, _, values in cut)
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
