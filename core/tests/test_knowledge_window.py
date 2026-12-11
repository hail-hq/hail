"""The best piece is read with the text around it (``index.with_window``)."""

import uuid

import numpy as np
from hailhq.core.knowledge.index import (
    WINDOW_CHARS,
    Hit,
    MemoryIndex,
    Piece,
    window,
    with_window,
)

DOC = uuid.uuid4()


def _piece(ordinal: int, text: str, *, doc=DOC, csv_row=None) -> Piece:
    return Piece(
        id=uuid.uuid4(),
        document_id=doc,
        document_name="datasheet.md",
        text=text,
        ordinal=ordinal,
        csv_row=csv_row,
    )


def test_the_window_leads_with_the_best_then_document_order() -> None:
    pieces = [_piece(i, f"part {i} " * 20) for i in range(6)]
    got = window(pieces[3], pieces)
    assert [p.ordinal for p in got] == [3, 0, 1, 2, 4, 5]


def test_the_window_stops_at_its_size() -> None:
    big = "x" * (WINDOW_CHARS // 2)
    pieces = [_piece(0, big), _piece(1, "best"), _piece(2, big), _piece(3, "far")]
    got = window(pieces[1], pieces)
    # One big side fits, the second big one would pass the size; the side
    # past it stays closed.
    assert [p.ordinal for p in got] == [1, 0]


def test_a_long_best_piece_leaves_the_text_around_it_whole() -> None:
    # The cap is on the text added, so the cost per search stays bounded
    # whatever the best piece's size.
    side = "y" * (WINDOW_CHARS // 3)
    pieces = [_piece(0, side), _piece(1, "z" * WINDOW_CHARS), _piece(2, side)]
    assert [p.ordinal for p in window(pieces[1], pieces)] == [1, 0, 2]


def test_the_window_stops_at_a_gap_and_keeps_to_its_document() -> None:
    other = _piece(2, "other document", doc=uuid.uuid4())
    pieces = [_piece(0, "far"), _piece(2, "best"), other, _piece(3, "next")]
    got = window(pieces[1], pieces)
    assert [p.text for p in got] == ["best", "next"]


def test_a_spreadsheet_row_stands_alone() -> None:
    rows = [_piece(i, f"row {i}", csv_row=i + 2) for i in range(3)]
    assert window(rows[1], rows) == [rows[1]]


def test_with_window_adds_to_the_hits_and_replaces_none() -> None:
    sheet = [_piece(i, f"table {i} " * 40) for i in range(3)]
    others = [_piece(0, f"other {i}", doc=uuid.uuid4()) for i in range(6)]
    hits = [Hit(sheet[1], 1.0), *(Hit(p, 0.5) for p in others)]
    got = with_window(hits, sheet, 6)
    assert [h.piece for h in got[:3]] == [sheet[1], sheet[0], sheet[2]]
    assert all(h.score == 1.0 for h in got[:3])
    # Every hit within the limit stays, after the window.
    assert [h.piece for h in got[3:]] == others[:5]
    # A neighbour that was a hit moves into the window, once.
    hits = [Hit(sheet[1], 1.0), Hit(others[0], 0.6), Hit(sheet[2], 0.5)]
    got = [h.piece for h in with_window(hits, sheet, 3)]
    assert got == [sheet[1], sheet[0], sheet[2], others[0]]
    # Alone, the best piece changes nothing.
    assert with_window(hits, [], 2) == hits[:2]


def test_the_memory_index_finds_the_pieces_around_one() -> None:
    sheet = [_piece(i, f"table {i}") for i in range(4)]
    row = _piece(0, "row", doc=uuid.uuid4(), csv_row=2)
    index = MemoryIndex([*sheet, row], np.zeros((5, 4), dtype=np.float32))
    assert {p.ordinal for p in index.nearby(sheet[1])} == {0, 2, 3}
    assert index.nearby(row) == []
