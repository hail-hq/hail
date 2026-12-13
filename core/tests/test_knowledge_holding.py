"""Pieces that hold a code, ranked by the question (``MemoryIndex.holding``)."""

import uuid

import numpy as np
from hailhq.core.knowledge.index import MemoryIndex, Piece
from hailhq.core.testing.knowledge import FakeEmbedder


def test_holding_ranks_only_the_pieces_with_the_code_one_per_document() -> None:
    sheet, serials, form = (uuid.uuid4() for _ in range(3))
    pieces = [
        # Another model's data sheet: the question's words, not the code.
        Piece(
            uuid.uuid4(),
            sheet,
            "sheet.md",
            "NG-K8000-TP rated output current 12.2 A",
            ordinal=0,
        ),
        # A serial list repeats the code in many rows.
        *(
            Piece(
                uuid.uuid4(),
                serials,
                "serials.csv",
                "SN1 NG-K8000-HY\nSN2 NG-K8000-HY",
                csv_row=r,
            )
            for r in (1, 3, 5)
        ),
        # A form names the code once, with the figure.
        Piece(
            uuid.uuid4(),
            form,
            "form.md",
            "Model NG-K8000-HY. Rated current In 11.6 A",
            ordinal=0,
        ),
    ]
    embed = FakeEmbedder()
    index = MemoryIndex(pieces, np.stack([embed.one(p.text) for p in pieces]))
    question = "NG-K8000-HY rated current"
    got = index.holding("NG-K8000-HY", question, embed.one(question), 3)
    # Never the other model's sheet, and the serial list once.
    assert sorted(h.piece.document_name for h in got) == ["form.md", "serials.csv"]
    # No vector: words alone.
    got = index.holding("NG-K8000-HY", question, None, 1)
    assert [h.piece.document_name for h in got] == ["form.md"]
    assert index.holding("NG-X9", question, None, 3) == []
