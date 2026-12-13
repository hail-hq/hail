"""Pieces that hold a code, ranked by the question (``MemoryIndex.holding``)."""

import uuid

import numpy as np
from hailhq.core.config import settings
from hailhq.core.knowledge.index import (
    MemoryIndex,
    Piece,
    holds_code,
    question_words,
)
from hailhq.core.testing.knowledge import FakeEmbedder


def test_holding_ranks_only_the_pieces_with_the_code_one_per_document(
    monkeypatch,
) -> None:
    # The fake embedder scores on its own scale (``min_similarity``).
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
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
    # No piece holds the code: None (the caller searches its words).
    assert index.holding("NG-X9", question, None, 3) is None


def test_a_code_split_by_speech_is_not_a_question_word() -> None:
    words = question_words("ng k 8000 hy rated current", "NG-K8000-HY")
    assert {"rated", "current"} <= set(words)
    # Every row of a serial list holds these: none is a question word.
    assert not {"ng", "k", "8000", "hy", "8000hy", "k8000hy"} & set(words)
    # A question word that is only part of one of the code's runs stays.
    assert "rate" in question_words("PRORATE-5000 rate of charge", "PRORATE-5000")


def test_a_code_keeps_its_closest_piece_and_more_need_the_floor(
    monkeypatch,
) -> None:
    """The closest piece always takes a place; more need
    ``min_similarity`` or a question word."""
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", 1.01)
    serials, form = uuid.uuid4(), uuid.uuid4()
    pieces = [
        Piece(uuid.uuid4(), serials, "serials.csv", "SN1 NG-K8000-HY", csv_row=1),
        Piece(uuid.uuid4(), form, "form.md", "NG-K8000-HY Nennstrom 11,6 A", ordinal=0),
    ]
    embed = FakeEmbedder()
    index = MemoryIndex(pieces, np.stack([embed.one(p.text) for p in pieces]))
    # The form's own text as the vector: first by meaning, and the only
    # one above a floor nothing clears.
    form_vector = embed.one(pieces[1].text)
    got = index.holding("NG-K8000-HY", "NG-K8000-HY?", form_vector, 2)
    assert [h.piece.document_name for h in got] == ["form.md"]
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    got = index.holding("NG-K8000-HY", "NG-K8000-HY?", form_vector, 2)
    assert [h.piece.document_name for h in got] == ["form.md", "serials.csv"]
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", 1.01)
    # No vector, no question word: one place per document, in index order.
    got = index.holding("NG-K8000-HY", "NG-K8000-HY?", None, 2)
    assert [h.piece.document_name for h in got] == ["serials.csv", "form.md"]
    # No vector and a question word none of them holds: still the code's
    # pieces, in document order.
    got = index.holding("NG-K8000-HY", "NG-K8000-HY reset steps", None, 2)
    assert [h.piece.document_name for h in got] == ["serials.csv", "form.md"]
    # No vector and a question word one of them holds: that one first, and
    # the other documents still fill the places left.
    got = index.holding("NG-K8000-HY", "NG-K8000-HY Nennstrom", None, 2)
    assert [h.piece.document_name for h in got] == ["form.md", "serials.csv"]
    # Nothing close enough: the closest piece only (one place per code).
    question = "NG-K8000-HY reset steps"
    assert len(index.holding("NG-K8000-HY", question, embed.one(question), 2)) == 1


def test_a_text_names_a_code_however_it_is_split() -> None:
    assert holds_code("Model ng k8000 hy, In 11.6 A", "NG-K8000-HY")
    assert holds_code(
        "ACME-POWERSTATION-48V200AH. Runtime 6 h", "ACME-POWERSTATION-48V200AH"
    )
    # Another model that shares most of its parts does not, nor a longer
    # code, nor a match that runs across two words.
    assert not holds_code("NG-K8000-TP rated current", "NG-K8000-HY")
    assert not holds_code("NG-K8000-HYB rated current", "NG-K8000-HY")
    assert not holds_code(
        "ACME-POWERSTATION-48V200AH-PRO runtime 12 h", "ACME-POWERSTATION-48V200AH"
    )
    assert not holds_code("open the tab 12 times", "AB-12")


def test_a_longer_code_that_holds_the_key_is_not_its_piece() -> None:
    """ "NG-K8000-HY-PRO" gives the search word "ngk8000hy" too: its sheet
    is not a piece of "NG-K8000-HY"."""
    pro, base = uuid.uuid4(), uuid.uuid4()
    pieces = [
        Piece(uuid.uuid4(), pro, "pro.md", "NG-K8000-HY-PRO rated current 14 A"),
        Piece(uuid.uuid4(), base, "base.md", "Model NG-K8000-HY. In 11.6 A"),
    ]
    index = MemoryIndex(pieces, np.zeros((2, 4), dtype=np.float32))
    got = index.holding("NG-K8000-HY", "NG-K8000-HY rated current", None, 3)
    assert [h.piece.document_name for h in got] == ["base.md"]
    # Only the longer code holds the key: none.
    only_pro = MemoryIndex(pieces[:1], np.zeros((1, 4), dtype=np.float32))
    assert only_pro.holding("NG-K8000-HY", "rated current", None, 3) is None


def test_the_code_s_own_words_do_not_use_up_the_question_words() -> None:
    filler = " ".join(f"w{n}x" for n in range(20))
    words = question_words(f"NG-K8000-HY {filler} rated current", "NG-K8000-HY")
    assert {"rated", "current"} <= set(words)


def test_a_slash_or_a_dot_ends_a_code() -> None:
    """A form that lists models with a slash, or a file name, names each."""
    assert holds_code("Model NG-K6000-HY/NG-K8000-HY In 11.6 A", "NG-K8000-HY")
    assert holds_code("See NG-K8000-HY.pdf", "NG-K8000-HY")
    assert not holds_code("NG-K8000-HY_PRO sheet", "NG-K8000-HY")


def test_a_piece_not_embedded_yet_still_fills_a_place(monkeypatch) -> None:
    """A form uploaded a minute ago has no vector yet: after the pieces
    ranked by meaning, it still takes a place left."""
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", 1.01)
    serials, form = uuid.uuid4(), uuid.uuid4()
    pieces = [
        Piece(uuid.uuid4(), serials, "serials.csv", "SN1 NG-K8000-HY", csv_row=1),
        Piece(uuid.uuid4(), form, "form.md", "Model NG-K8000-HY In 11.6 A"),
    ]
    embed = FakeEmbedder()
    vectors = np.stack([embed.one(pieces[0].text), np.zeros_like(embed.one("x"))])
    index = MemoryIndex(pieces, vectors)
    got = index.holding("NG-K8000-HY", "NG-K8000-HY?", embed.one("NG-K8000-HY?"), 2)
    assert [h.piece.document_name for h in got] == ["serials.csv", "form.md"]
