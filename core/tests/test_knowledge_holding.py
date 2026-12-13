"""Pieces that hold a code, ranked by the question (``MemoryIndex.holding``)."""

import uuid

import numpy as np
from hailhq.core.config import settings
from hailhq.core.knowledge.index import MemoryIndex, Piece, question_words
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


def test_a_code_split_by_speech_is_not_a_question_word() -> None:
    words = question_words("ng k 8000 hy rated current", "NG-K8000-HY")
    assert {"rated", "current"} <= set(words)
    # Every row of a serial list holds these: none is a question word.
    assert not {"ng", "k", "8000", "hy", "8000hy", "k8000hy"} & set(words)


def test_pieces_with_no_question_word_rank_by_meaning_only(monkeypatch) -> None:
    """With no question word in any of them, the word ranking adds no
    order of its own (index order would push a serial row up). Only pieces
    close enough in meaning (``min_similarity``) take a place."""
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    serials, form = uuid.uuid4(), uuid.uuid4()
    pieces = [
        Piece(uuid.uuid4(), serials, "serials.csv", "SN1 NG-K8000-HY", csv_row=1),
        Piece(uuid.uuid4(), form, "form.md", "NG-K8000-HY Nennstrom 11,6 A", ordinal=0),
    ]
    embed = FakeEmbedder()
    index = MemoryIndex(pieces, np.stack([embed.one(p.text) for p in pieces]))
    # The form's own text as the vector: first by meaning.
    got = index.holding("NG-K8000-HY", "NG-K8000-HY?", embed.one(pieces[1].text), 2)
    assert [h.piece.document_name for h in got] == ["form.md", "serials.csv"]
    assert index.holding("NG-K8000-HY", "NG-K8000-HY?", None, 2) == []
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", 1.01)
    got = index.holding("NG-K8000-HY", "NG-K8000-HY?", embed.one(pieces[1].text), 2)
    assert got == []
