"""Puts a PDF page's own text into tables, and checks every cell's place.

A model says which piece of text is in which cell, by number only: it never
writes a word or a figure, so the text is always the file's. ``read_table``
then checks the answer against where each piece is printed on the page. A
table is refused, with the reasons, unless:

* every piece is used once (a merged cell's pieces are repeated in the cells
  it covers), and no piece printed inside the table is left out;
* each cell is printed left of every cell in the columns after its own, and
  above every cell in the rows after its own. A swapped label, figure or
  column name fails this;
* a cell's pieces are given in reading order, and one that is no label holds
  no wide gap: figures of two columns are not one cell;
* a merged cell, and a cell next to an empty one, sits where the columns and
  rows it covers are: in their middle, or against the edge they start or end
  at. A figure stretched over one product too many fails this;
* a value printed at the edge of its first or last column (or row), and not
  into the next, stays in that one alone when the others have names of their
  own: the page does not show it is merged, and an empty cell is never wrong.

No model call and no I/O here: ``pdf_pages`` asks the model.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import pairwise
from statistics import median

# Points two edges may be apart and still count as the same place.
_SLACK = 1.0
_ALIGNED = 2.5
# How far from the middle of its columns a merged cell may sit, as a part of
# the distance to the next column. One column too many moves the middle by
# half of it.
_OFF_CENTER = 0.3
# The largest table taken: its columns, its cells, and its text with each
# merged cell's text written in every cell it covers.
_MAX_COLUMNS = 60
_MAX_CELLS = 6000
_MAX_TEXT = 400_000
# A gap in a line of a cell wider than this many times the text's height is
# the space between two columns.
_COLUMN_GAP = 2.0
# Reasons given back at most.
_MAX_REASONS = 30


@dataclass(frozen=True)
class Piece:
    """Text printed together on one line, and its box in points from the
    page's top left corner."""

    text: str
    left: float
    right: float
    top: float
    bottom: float


@dataclass(frozen=True)
class Table:
    """A table that passed the check."""

    names: list[str] | None  # the column names; None when it prints none
    rows: list[list[str]]
    pieces: frozenset[int]  # every piece it uses, its title's included
    title: str
    titled: tuple[int, ...]  # the title's pieces
    top: float  # of its cells
    columns: list[float | None]  # the middle of each column

    def markdown(self, names: list[str] | None = None) -> str:
        """The table as Markdown, under ``names`` when it has none."""
        head = self.names or names or [""] * len(self.columns)
        lines = [head, ["---"] * len(head), *self.rows]
        return "\n".join(f"| {' | '.join(cells)} |" for cells in lines)


@dataclass(frozen=True)
class _Cell:
    pieces: tuple[int, ...]
    # First and last row, and first and last column.
    rows: tuple[int, int]
    columns: tuple[int, int]
    # Where it is printed: top and bottom, left and right.
    down: tuple[float, float]
    across: tuple[float, float]


def joined(pieces: list[Piece]) -> str:
    """The pieces as one line of text. PDFium writes U+FFFE for the hyphen
    that breaks a word over two lines: the word is joined."""
    text = ""
    for piece in pieces:
        if text.endswith("\ufffe"):
            text = text[:-1] + piece.text
        else:
            text = f"{text} {piece.text}" if text else piece.text
    return " ".join(text.replace("\ufffe", "").split())


def may_hold_a_table(pieces: list[Piece]) -> bool:
    """True when two lines or more hold text with a gap in it. A page of
    prose alone is not worth a model call."""
    lines = 0
    bottom = float("-inf")
    held = 0
    for piece in sorted(pieces, key=lambda p: p.top + p.bottom):
        if (piece.top + piece.bottom) / 2 < bottom:
            held += 1
            lines += held == 2
            # A tall piece (a turned text) does not hide the lines beside it.
            bottom = min(bottom, piece.bottom)
        else:
            bottom, held = piece.bottom, 1
    return lines >= 2


Grid = list[list[tuple[int, ...]]]


@dataclass(frozen=True)
class Place:
    """Where a column (or row) is printed: the usual start, middle and end of
    its cells, and whether they line up on their starts or on their ends."""

    start: float
    middle: float
    end: float
    by_start: bool
    by_end: bool


def _parse(rows: list[str], count: int) -> Grid:
    """The model's rows as piece numbers. ``ValueError`` holds the reasons."""
    widest = max((row.count("|") + 1 for row in rows), default=0)
    if widest > _MAX_COLUMNS or widest * len(rows) > _MAX_CELLS:
        raise ValueError("the table is too large")
    out: Grid = []
    wrong: list[str] = []
    for number, row in enumerate(rows, start=1):
        try:
            cells = [
                tuple(int(i) for i in cell.split(",") if i.strip())
                for cell in row.split("|")
            ]
        except ValueError:
            wrong.append(f"row {number} holds something else than piece numbers")
            continue
        if any(not 0 <= i < count for cell in cells for i in cell):
            wrong.append(f"row {number} has a number that is no piece: {row}")
        elif any(len(set(cell)) < len(cell) for cell in cells):
            wrong.append(f"row {number} has a piece twice in one cell")
        out.append(cells)
    if wrong or not out:
        raise ValueError("\n".join(wrong[:_MAX_REASONS]) or "the table has no rows")
    return out


def _across(ids: tuple[int, ...], pieces: list[Piece]) -> tuple[float, float]:
    held = [pieces[i] for i in ids]
    return min(p.left for p in held), max(p.right for p in held)


def _place(boxes: list[tuple[float, float]]) -> Place | None:
    if not boxes:
        return None
    lines = [[b[0] for b in boxes], [(b[0] + b[1]) / 2 for b in boxes]]
    lines.append([b[1] for b in boxes])
    usual = [median(line) for line in lines]
    # How far the cells are from their usual line, on average.
    off = [
        sum(abs(value - line_at) for value in line) / len(line)
        for line, line_at in zip(lines, usual)
    ]
    return Place(*usual, by_start=off[0] <= off[1], by_end=off[2] <= off[1])


def _fit(
    box: tuple[float, float], first: int, last: int, places: list[Place | None]
) -> str:
    """How a cell printed at ``box`` sits in the columns (or rows) ``first``
    to ``last``: in the "middle", at their "start" or "end", or "" when it
    does not."""
    start, end = places[first], places[last]
    if start is None or end is None:
        return ""
    near = [
        abs(places[p].middle - places[q].middle)
        for p, q in ((first - 1, first), (last, last + 1), (first, first + 1))
        if 0 <= p and q < len(places) and places[p] and places[q]
    ]
    room = max(_OFF_CENTER * min(near, default=0.0), _SLACK)
    if abs((box[0] + box[1]) / 2 - (start.middle + end.middle) / 2) <= room:
        return "middle"
    if start.by_start and abs(box[0] - start.start) <= _ALIGNED:
        return "start"
    if end.by_end and abs(box[1] - end.end) <= _ALIGNED:
        return "end"
    return ""


def _held(
    box: tuple[float, float],
    first: int,
    last: int,
    places: list[Place | None],
    empty_before: bool,
    empty_after: bool,
) -> bool:
    """True when a cell printed at ``box`` covers exactly the columns (or
    rows) ``first`` to ``last``. Printed against one edge, with an empty cell
    after its other end, it covers only what its text reaches."""
    fit = _fit(box, first, last, places)
    start, end = places[first], places[last]
    if fit == "start" and empty_after:
        after = places[last + 1]
        return (first == last or box[1] > end.start + _SLACK) and (
            after is None or box[1] <= after.start + _SLACK
        )
    if fit == "end" and empty_before:
        before = places[first - 1]
        return (first == last or box[0] < start.end - _SLACK) and (
            before is None or box[0] >= before.end - _SLACK
        )
    return bool(fit)


def _runs(row: list[tuple[int, ...]]) -> list[tuple[tuple[int, ...], int, int]]:
    """A row's cells, empty ones too, with the first and last column each
    covers. Cells side by side with the same pieces, or none, are one."""
    out: list[tuple[tuple[int, ...], int, int]] = []
    for x, ids in enumerate(row):
        if out and out[-1][0] == ids:
            out[-1] = (ids, out[-1][1], x)
        else:
            out.append((ids, x, x))
    return out


def _laid_out(
    cells: list[tuple[int, ...]], places: list[Place | None], pieces: list[Piece]
) -> list[tuple[int, ...]] | None:
    """The row whose cells, in this order, each sit where they are printed.
    None when there is no such row, or more than one."""
    width = len(places)
    # The ways to fill the columns before ``x`` with the cells so far.
    ways: dict[int, list[list[tuple[int, ...]]]] = {0: [[]]}
    for n, ids in enumerate(cells):
        box = _across(ids, pieces) if ids else None
        before = n > 0 and not cells[n - 1]
        after = n + 1 < len(cells) and not cells[n + 1]
        longer: dict[int, list[list[tuple[int, ...]]]] = {}
        for first, rows in ways.items():
            for last in range(first, width - (len(cells) - n - 1)):
                if box is None or _held(box, first, last, places, before, after):
                    longer.setdefault(last + 1, []).extend(
                        [*row, *[ids] * (last - first + 1)] for row in rows[:2]
                    )
        ways = longer
    found = ways.get(width, [])
    return found[0] if len(found) == 1 else None


def _past_first(box: tuple[float, float], places: list[Place | None]) -> bool:
    """True when ``box`` is printed right of the first column, and not in
    the middle of the table (a centered section's name)."""
    first, last = places[0], places[-1]
    if first is None or last is None or len(places) < 2:
        return False
    middle = (first.start + last.end) / 2
    room = _OFF_CENTER * (last.middle - first.middle) / (len(places) - 1)
    centered = abs((box[0] + box[1]) / 2 - middle) <= room
    return box[0] > first.end + _SLACK and not centered


def _settled(grid: Grid, width: int, pieces: list[Piece]) -> Grid:
    """The grid with the reach of its merged cells taken from the page. The
    model says well which cells a row has, in which order, but it often
    counts one column too many or too few under a merged one. A row whose
    cells do not fit is laid out again when only one way fits the page. What
    cannot be settled stays as given: ``read_table`` refuses it."""
    boxes: list[list[tuple[float, float]]] = [[] for _ in range(width)]
    for row in grid:
        if len(row) == width:
            for ids, first, last in _runs(row):
                if ids and first == last:
                    boxes[first].append(_across(ids, pieces))
    places = [_place(b) for b in boxes]
    out: Grid = []
    for row in grid:
        runs = _runs(row)
        if not any(ids for ids, _, _ in runs[1:]):
            # Empty, or a section's name across the table. A text given for
            # the first column alone but printed past it is neither: it
            # stays as given, and the check of the order refuses it.
            ids, _, last = runs[0]
            if not ids or last > 0 or not _past_first(_across(ids, pieces), places):
                row = [ids] * width
            out.append(row)
            continue
        fits = len(row) == width and all(
            _held(
                _across(ids, pieces),
                first,
                last,
                places,
                first > 0 and not row[first - 1],
                last + 1 < width and not row[last + 1],
            )
            for ids, first, last in runs
            if ids and (first != last or not all(row))
        )
        if not fits:
            row = _laid_out([ids for ids, _, _ in runs], places, pieces) or row
        out.append(row)
    wrong = [
        f"row {number} has {len(row)} cells, not {width}: "
        + "|".join(",".join(str(i) for i in ids) for ids in row)
        for number, row in enumerate(out, start=1)
        if len(row) != width
    ]
    if wrong:
        raise ValueError("\n".join(wrong[:_MAX_REASONS]))
    return out


def _backwards(a: Piece, b: Piece) -> bool:
    """True when ``b``, given right after ``a``, is printed before it: to its
    left on the same line, or above it. Turned lines, and scripts that run
    right to left, have another order: not checked."""
    if any(len(p.text) > 2 and p.right - p.left < p.bottom - p.top for p in (a, b)):
        return False
    if any(unicodedata.bidirectional(c) in ("R", "AL") for c in a.text + b.text):
        return False
    same_line = a.top < (b.top + b.bottom) / 2 < a.bottom
    if same_line:
        return b.right <= a.left + _SLACK
    return b.bottom <= a.top + _SLACK and b.left < a.right and a.left < b.right


def _spread(held: list[Piece]) -> bool:
    """True when two neighbours on one line of a cell stand a column apart."""
    for a in held:
        after = [
            b.left - a.right
            for b in held
            if b.left >= a.right - _SLACK and a.top < (b.top + b.bottom) / 2 < a.bottom
        ]
        if after and min(after) > _COLUMN_GAP * (a.bottom - a.top):
            return True
    return False


def _cells(grid: Grid, pieces: list[Piece]) -> list[_Cell]:
    """The grid's cells, a merged one once. ``ValueError`` when a piece is
    in two cells that are not one block."""
    places: dict[tuple[int, ...], list[tuple[int, int]]] = {}
    for y, row in enumerate(grid):
        for x, ids in enumerate(row):
            if ids:
                places.setdefault(ids, []).append((y, x))
    wrong = [
        f'piece {i} "{pieces[i].text}" is in different cells'
        for i, n in Counter(i for ids in places for i in ids).items()
        if n > 1
    ]
    cells = []
    for ids, spots in places.items():
        ys, xs = {y for y, _ in spots}, {x for _, x in spots}
        rows, columns = (min(ys), max(ys)), (min(xs), max(xs))
        size = (rows[1] - rows[0] + 1) * (columns[1] - columns[0] + 1)
        if len(spots) != size:
            wrong.append(f"{_named(ids, pieces)} is repeated in cells apart")
            continue
        held = [pieces[i] for i in ids]
        if any(_backwards(a, b) for a, b in pairwise(held)):
            wrong.append(f"{_named(ids, pieces)} is not in reading order")
            continue
        # A label may stand apart from its symbol or unit in one cell.
        if columns[0] > 0 and _spread(held):
            wrong.append(f"{_named(ids, pieces)} holds text of more than one column")
            continue
        cells.append(
            _Cell(
                pieces=ids,
                rows=rows,
                columns=columns,
                down=(min(p.top for p in held), max(p.bottom for p in held)),
                across=_across(ids, pieces),
            )
        )
    if wrong:
        raise ValueError("\n".join(wrong[:_MAX_REASONS]))
    return cells


def _named(ids: tuple[int, ...], pieces: list[Piece]) -> str:
    numbers = ",".join(str(i) for i in ids)
    return f'{numbers} "{joined([pieces[i] for i in ids])[:60]}"'


Span = Callable[[_Cell], tuple[int, int]]
Box = Callable[[_Cell], tuple[float, float]]


def _out_of_order(cells: list[_Cell], span: Span, box: Box) -> list[tuple]:
    """Pairs of cells printed in another order than their columns (or rows)
    say: both edges of the first must come before the second's."""
    wrong = []
    ending = sorted(cells, key=lambda c: span(c)[1])
    # Of the cells that end before the current one starts, the ones whose
    # start and end are printed furthest.
    furthest: list[_Cell | None] = [None, None]
    done = 0
    for cell in sorted(cells, key=lambda c: span(c)[0]):
        while done < len(ending) and span(ending[done])[1] < span(cell)[0]:
            for edge in (0, 1):
                best = furthest[edge]
                if best is None or box(ending[done])[edge] > box(best)[edge]:
                    furthest[edge] = ending[done]
            done += 1
        for edge in (0, 1):
            before = furthest[edge]
            if before and box(before)[edge] > box(cell)[edge] - _SLACK:
                wrong.append((before, cell))
                break
    return wrong


def _places(cells: list[_Cell], span: Span, box: Box, count: int) -> list[Place | None]:
    """Where each column (or row) is printed, from the cells in it alone.
    None when every cell of it is merged."""
    return [_place([box(c) for c in cells if span(c) == (n, n)]) for n in range(count)]


def _in_their_own_row(
    grid: Grid, cells: list[_Cell], places: list[Place | None]
) -> Grid | None:
    """The grid with each value that is given to several rows, but printed in
    the first or last of them and not into the next one, in that row alone.
    Such a text may stand for
    the rows beside it only when it is their group's name: no column before
    it tells those rows apart. None when nothing changes."""
    out = None
    for cell in cells:
        first, last = cell.rows
        if first == last:
            continue
        fit = _fit(cell.down, first, last, places)
        if fit == "start":
            own, beside = first, places[first + 1]
            reaches = beside is not None and cell.down[1] > beside.start + _SLACK
        elif fit == "end":
            own, beside = last, places[last - 1]
            reaches = beside is not None and cell.down[0] < beside.end - _SLACK
        else:
            continue
        if reaches:
            continue
        covered = grid[first : last + 1]
        if not any(
            len({row[x] for row in covered if row[x]}) > 1
            for x in range(cell.columns[0])
        ):
            continue
        out = out or [list(row) for row in grid]
        for y in range(first, last + 1):
            if y != own:
                for x in range(cell.columns[0], cell.columns[1] + 1):
                    out[y][x] = ()
    return out


def _under_its_own_name(
    grid: Grid, header: int, cells: list[_Cell], places: list[Place | None]
) -> Grid | None:
    """The grid with each value that is given to several columns with names
    of their own, but printed at the edge of the first or last and not into
    the next one, in that column alone. It may be a merged cell's, but the
    page does not show it: the other columns are then empty, never wrong.
    None when nothing changes."""
    out = None
    for cell in cells:
        first, last = cell.columns
        if first == last or cell.rows[0] < header:
            continue
        fit = _fit(cell.across, first, last, places)
        if fit == "start":
            own, beside = first, places[first + 1]
            reaches = beside is not None and cell.across[1] > beside.start + _SLACK
        elif fit == "end":
            own, beside = last, places[last - 1]
            reaches = beside is not None and cell.across[0] < beside.end - _SLACK
        else:
            continue
        named = {tuple(row[x] for row in grid[:header]) for x in range(first, last + 1)}
        if reaches or len(named) < 2 or cell.columns == (0, len(places) - 1):
            continue
        out = out or [list(row) for row in grid]
        for y in range(cell.rows[0], cell.rows[1] + 1):
            for x in range(first, last + 1):
                if x != own:
                    out[y][x] = ()
    return out


def _misplaced(
    cells: list[_Cell],
    span: Span,
    other: Span,
    box: Box,
    at: Callable[[int, int], tuple[int, ...]],
    count: int,
) -> list[_Cell]:
    """Merged cells, and cells next to an empty one, that are not printed
    where the columns (or rows) they cover are."""
    places = _places(cells, span, box, count)
    wrong = []
    for cell in cells:
        first, last = span(cell)
        lines = range(other(cell)[0], other(cell)[1] + 1)
        empty_before = first > 0 and any(not at(line, first - 1) for line in lines)
        empty_after = last < count - 1 and any(not at(line, last + 1) for line in lines)
        merged = first != last
        if not (merged or empty_before or empty_after):
            continue
        if first == 0 and last == count - 1:
            continue
        if places[first] is None or places[last] is None:
            # Nothing to compare with: only the order was checked.
            continue
        if not _held(box(cell), first, last, places, empty_before, empty_after):
            wrong.append(cell)
    return wrong


def _text(ids: tuple[int, ...], pieces: list[Piece]) -> str:
    # "|" is Markdown's column break.
    return joined([pieces[i] for i in ids]).replace("|", "/")


def read_table(answer: dict, pieces: list[Piece]) -> Table:
    """The model's table (``pdf_pages``' schema) with the pieces' text.
    ``ValueError`` holds why it does not fit the page, a line per reason,
    for the model's second try."""
    given = _parse(answer["rows"], len(pieces))
    reasons = ""
    # Rows of different lengths: the usual one first, then the others (the
    # header's may be the right one).
    for width, _ in Counter(len(row) for row in given).most_common():
        try:
            return _table(answer, _settled(given, width, pieces), width, pieces)
        except ValueError as exc:
            reasons = reasons or str(exc)
    raise ValueError(reasons)


def _table(answer: dict, grid: Grid, width: int, pieces: list[Piece]) -> Table:
    """The table of ``grid``, checked (``read_table``)."""
    height = len(grid)
    header = answer["header_rows"]
    if not 0 <= header < height:
        raise ValueError("the table has no rows under its column names")
    cells = _cells(grid, pieces)
    if not cells:
        raise ValueError("the table is empty")

    def rows(cell: _Cell) -> tuple[int, int]:
        return cell.rows

    def columns(cell: _Cell) -> tuple[int, int]:
        return cell.columns

    def down(cell: _Cell) -> tuple[float, float]:
        return cell.down

    def across(cell: _Cell) -> tuple[float, float]:
        return cell.across

    def name(cell: _Cell) -> str:
        return _named(cell.pieces, pieces)

    wrong = [
        f"{name(a)} is not printed left of {name(b)}"
        for a, b in _out_of_order(cells, columns, across)
    ]
    wrong += [
        f"{name(a)} is not printed above {name(b)}"
        for a, b in _out_of_order(cells, rows, down)
    ]
    used = {i for cell in cells for i in cell.pieces}
    left, right = min(c.across[0] for c in cells), max(c.across[1] for c in cells)
    top, bottom = min(c.down[0] for c in cells), max(c.down[1] for c in cells)
    wrong += [
        f'piece {i} "{p.text[:60]}" is printed inside the table but left out'
        for i, p in enumerate(pieces)
        if i not in used
        and left < (p.left + p.right) / 2 < right
        and top < (p.top + p.bottom) / 2 < bottom
    ]
    if not wrong:
        once = _in_their_own_row(grid, cells, _places(cells, rows, down, height))
        if once is None:
            once = _under_its_own_name(
                grid, header, cells, _places(cells, columns, across, width)
            )
        if once is not None:
            return _table(answer, once, width, pieces)
        wrong = [
            f"{name(c)} is not printed in the middle of columns "
            f"{c.columns[0] + 1} to {c.columns[1] + 1}: it covers others"
            for c in _misplaced(
                cells, columns, rows, across, lambda y, x: grid[y][x], width
            )
        ]
        wrong += [
            f"{name(c)} is not printed in the middle of rows "
            f"{c.rows[0] + 1} to {c.rows[1] + 1}: it covers others"
            for c in _misplaced(
                cells, rows, columns, down, lambda x, y: grid[y][x], height
            )
        ]
    if wrong:
        raise ValueError("\n".join(wrong[:_MAX_REASONS]))

    size = sum(len(pieces[i].text) for row in grid for ids in row for i in ids)
    if size > _MAX_TEXT:
        raise ValueError("the table is too large")

    title = tuple(
        dict.fromkeys(
            i for i in answer["title"] if 0 <= i < len(pieces) and i not in used
        )
    )
    names = None
    if header:
        names = []
        for x in range(width):
            parts = dict.fromkeys(_text(grid[y][x], pieces) for y in range(header))
            names.append(" / ".join(p for p in parts if p))
    body = []
    for row in grid[header:]:
        texts = [_text(ids, pieces) for ids in row]
        if width > 1 and len(set(row)) == 1:
            # A section's name across the whole table: once is enough.
            texts[1:] = [""] * (width - 1)
        body.append(texts)
    middles = _places(cells, columns, across, width)
    return Table(
        names=names,
        rows=body,
        pieces=frozenset(used | set(title)),
        title=joined([pieces[i] for i in title]),
        titled=title,
        top=top,
        columns=[m.middle if m else None for m in middles],
    )


def with_its_own_title(table: Table, pieces: list[Piece], others: set[int]) -> Table:
    """``table``, without its title when that may be another table's: when it
    is not printed above the table, or a piece of ``others`` (the page's
    other tables) stands between the two. The title then stays as text."""
    title = [pieces[i] for i in table.titled]
    if not title:
        return table
    cells = [pieces[i] for i in table.pieces - set(table.titled)]
    left, right = min(p.left for p in cells), max(p.right for p in cells)
    bottom = max(p.bottom for p in title)
    above = (
        bottom <= table.top + (title[-1].bottom - title[-1].top) / 2
        and min(p.left for p in title) < right
        and left < max(p.right for p in title)
    )
    between = any(
        min(p.top for p in title) < (p.top + p.bottom) / 2 < table.top
        and p.left < right
        and left < p.right
        for p in (pieces[i] for i in others)
    )
    if above and not between:
        return table
    return replace(table, title="", titled=(), pieces=table.pieces - set(table.titled))


def _on_a_line(piece: Piece, cells: list[Piece]) -> bool:
    middle = (piece.top + piece.bottom) / 2
    return any(abs((q.top + q.bottom) / 2 - middle) <= _ALIGNED for q in cells)


def left_beside(table: Table, pieces: list[Piece], others: set[int]) -> list[str]:
    """Why ``table`` lacks its first or last column: pieces no table holds
    (``others``: the page's other tables), printed under one another, each
    on the line of a row, beside two thirds of its rows or more."""
    cells = [pieces[i] for i in table.pieces - set(table.titled)]
    left, right = min(p.left for p in cells), max(p.right for p in cells)
    beside = [
        (i, p)
        for i, p in enumerate(pieces)
        if i not in table.pieces
        and i not in others
        and (p.right <= left + _SLACK or p.left >= right - _SLACK)
        and any(q.top < (p.top + p.bottom) / 2 < q.bottom for q in cells)
    ]
    rows = len(table.rows) + (table.names is not None)
    # Lines of a paragraph beside the table miss the rows' lines.
    on_a_row = {i for i, p in beside if _on_a_line(p, cells)}
    if len(on_a_row) < max(2, rows * 2 / 3):
        return []
    for edge in (
        lambda p: p.left,
        lambda p: p.right,
        lambda p: (p.left + p.right) / 2,
    ):
        line = sorted(beside, key=lambda at: edge(at[1]))
        start = end = 0
        # Each run of pieces within _ALIGNED of one of them, once.
        for _, first in line:
            while edge(first) - edge(line[start][1]) > _ALIGNED:
                start += 1
            while end < len(line) and edge(line[end][1]) - edge(first) <= _ALIGNED:
                end += 1
            size = end - start
            if size < max(2, rows * 2 / 3):
                continue
            column = sorted(line[start:end], key=lambda at: at[0])
            found = sum(i in on_a_row for i, _ in column)
            if found >= max(2, rows * 2 / 3, size * 2 / 3):
                return [
                    f'piece {i} "{p.text[:60]}" is printed beside the table\'s '
                    "rows but left out"
                    for i, p in column[:_MAX_REASONS]
                ]
    return []


def _same_title(title: str, before: str) -> bool:
    """True for the title of the table before, also with a note in brackets
    after it ("(continued)", in any language)."""
    title, before = title.casefold(), before.casefold()
    if title == before:
        return True
    rest = title.removeprefix(before).strip()
    return (
        bool(before)
        and title.startswith(before)
        and rest[0] in "([（［"
        and rest[-1] in ")]）］"
    )


def goes_on(table: Table, before: Table, names: list[str]) -> bool:
    """True when ``table`` (no column names of its own) is printed under the
    same columns as ``before``, the last table of the page before, whose
    column names are ``names``. Not when it has another title, or its first row starts like them: a
    new table's own names, taken for a row."""
    if table.names is not None or len(table.columns) != len(before.columns):
        return False
    if table.title and not _same_title(table.title, before.title):
        return False
    if names[0] and table.rows[0][0] == names[0]:
        return False
    pairs = [
        (n, a, b)
        for n, (a, b) in enumerate(zip(table.columns, before.columns))
        if a is not None and b is not None
    ]
    known = [b for _, _, b in pairs]
    gaps = [b - a for a, b in pairwise(known)]
    if not gaps:
        return False
    room = _OFF_CENTER * min(gaps)
    # The first column holds labels of any length: its middle says nothing.
    return all(abs(a - b) <= room for n, a, b in pairs if n)
