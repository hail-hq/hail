"""Hybrid search over pieces held in memory, for one call.

A call loads its workspace's pieces once (``hailhq.voicebot.knowledge``) and
asks this index on every caller turn: cosine similarity over the
embeddings, plus BM25 over ``text.terms`` (the same words the SQL search
uses), merged with reciprocal rank fusion (``fuse``). Both lists keep only
pieces that clear a floor (``min_similarity``, ``MIN_BM25``). The meaning
floor drops only clear junk, so most questions bring their best pieces and
the model is told to use them only when they answer (``prompts``). A piece
with no vector of the current model (a zero row) is found by keywords
only. Filler
messages are not searched at all, in calls, texts or email
(``hailhq.voicebot.knowledge.worth_searching``).

``Hit`` and ``fuse`` are shared with the SQL search (``search``).
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeVar
from uuid import UUID

import numpy as np
import regex
from hailhq.core.config import settings
from hailhq.core.knowledge.tags import tag_key
from hailhq.core.knowledge.text import (
    MAX_QUERY_TERMS,
    TARGET_PIECE_TOKENS,
    name_terms,
    query_terms,
    terms,
)

__all__ = [
    "CANDIDATES",
    "MIN_BM25",
    "MIN_IDF_PIECES",
    "RRF_K",
    "WINDOW_CHARS",
    "WINDOW_PIECES",
    "WINDOW_SPAN",
    "Hit",
    "MemoryIndex",
    "Piece",
    "code_key",
    "fuse",
    "has_neighbours",
    "holding_order",
    "holds_code",
    "min_similarity",
    "one_per_document",
    "question_words",
    "window",
    "with_window",
]

# Each list's best pieces taken into the fusion.
CANDIDATES = 20
# Reciprocal rank fusion constant (Cormack et al. 2009).
RRF_K = 60
# The best piece is read with the text around it, up to this many pieces'
# worth (``with_window``): enough for the other tables of a short data
# sheet. The text around it is at most ``WINDOW_PIECES - 1`` pieces' worth,
# about 800 tokens more per search, however short the best piece is.
WINDOW_PIECES = 3
# About four characters per token.
WINDOW_CHARS = WINDOW_PIECES * TARGET_PIECE_TOKENS * 4
# The most text added around the best piece.
_AROUND_CHARS = (WINDOW_PIECES - 1) * TARGET_PIECE_TOKENS * 4
# Pieces read on each side of the best one, at most.
WINDOW_SPAN = 8


def min_similarity() -> float:
    """The cosine floor for a piece found by meaning only
    (``hail_embedding_min_similarity``). Each model scores on its own
    scale, so the floor follows the configured model; the measurements are
    in docs/operations/knowledge-base.md."""
    return settings.hail_embedding_min_similarity


# BM25 floor: about one fairly rare word in common.
MIN_BM25 = 1.5
# The idf counts at least this many pieces, so a workspace with a handful of
# pieces still finds its words (with 1 piece, every idf would be near 0).
MIN_IDF_PIECES = 20
# A piece's id or index row (``holding_order``).
_K = TypeVar("_K")

_K1 = 1.2
_B = 0.75


@dataclass(frozen=True)
class Piece:
    """A stored piece and the document it came from."""

    id: UUID
    document_id: UUID
    document_name: str
    text: str
    page: int | None = None
    csv_row: int | None = None
    # Place in its document (``knowledge_pieces.ordinal``).
    ordinal: int | None = None


@dataclass(frozen=True)
class Hit:
    """A search result: the piece and its fused score (higher is better)."""

    piece: Piece
    score: float


def has_neighbours(piece: Piece) -> bool:
    """A piece whose neighbours in its document continue it: text split at a
    size limit (a table, a section). A spreadsheet row stands alone."""
    return piece.ordinal is not None and piece.csv_row is None


def window(best: Piece, nearby: Sequence[Piece]) -> list[Piece]:
    """``best`` first (a file can hold several products: the asked one
    leads), then the text around it in document order, so a table's header
    comes before its rows. The text grows one more piece on each side at a
    time while the added text stays within
    ``WINDOW_PIECES - 1`` pieces' worth. A side stops at a gap, at its end,
    or at a piece too long to fit."""
    if not has_neighbours(best):
        return [best]
    by_ordinal = {
        p.ordinal: p
        for p in nearby
        if p.document_id == best.document_id and has_neighbours(p)
    }
    chosen, size = [best], 0
    open_sides = {-1, 1}
    for step in range(1, WINDOW_SPAN + 1):
        for side in (-1, 1):
            if side not in open_sides:
                continue
            piece = by_ordinal.get(best.ordinal + side * step)
            if piece is None or size + len(piece.text) > _AROUND_CHARS:
                open_sides.discard(side)
                continue
            chosen.append(piece)
            size += len(piece.text)
        if not open_sides:
            break
    return [best, *sorted(chosen[1:], key=lambda p: p.ordinal)]


def with_window(hits: list[Hit], nearby: Sequence[Piece], limit: int) -> list[Hit]:
    """``hits`` with the best one read with the text around it (``window``):
    a data sheet's tables are often split over several small pieces, and
    the search finds the one that names the question's words. The window
    adds to the ``limit`` hits and replaces none of them: a reply holds
    every piece it held without the window, plus at most
    ``WINDOW_PIECES - 1`` pieces' worth of text. Its pieces take the best
    one's score."""
    if not hits:
        return hits
    best = hits[0]
    pieces = window(best.piece, nearby)
    if len(pieces) == 1:
        return hits[:limit]
    lead = [Hit(p, best.score) for p in pieces]
    seen = {p.id for p in pieces}
    rest = [h for h in hits[1:limit] if h.piece.id not in seen]
    return [*lead, *rest]


def fuse(ranked: Sequence[Sequence[UUID]], limit: int) -> list[tuple[UUID, float]]:
    """Reciprocal rank fusion of several best-first id lists."""
    scores: dict[UUID, float] = {}
    for ids in ranked:
        for rank, piece_id in enumerate(ids):
            scores[piece_id] = scores.get(piece_id, 0.0) + 1.0 / (RRF_K + rank + 1)
    return sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]


def code_key(code: str) -> str:
    """The search word a piece holds when it names ``code`` in full."""
    return tag_key("serial_id", code)


def question_words(query: str, code: str) -> list[str]:
    """``query``'s search words without ``code``'s own: its words, and its
    letter and digit runs joined in any unbroken stretch, however the query
    splits it ("ng k 8000 hy" gives "k", "8000" and "8000hy"). A word that
    is only part of a run ("rate" in "PRORATE-5000") stays."""
    runs = re.findall(r"[^\W\d_]+|\d+", code.casefold())
    own = set(terms(code)) | {
        "".join(runs[i:j])
        for i in range(len(runs))
        for j in range(i + 1, len(runs) + 1)
    }
    # The code's own words are left out before the cap: a code gives about
    # ten of them, which would push the question's last words past it.
    words = dict.fromkeys(terms(query))
    return [w for w in words if w not in own][:MAX_QUERY_TERMS]


def holding_order(
    rows: Sequence[_K],
    similarity: dict[_K, float] | None,
    word_scores: dict[_K, float],
) -> list[list[_K]]:
    """The rankings to fuse for the pieces that hold a code (``rows``, in
    index order), one rule for calls and replies:

    - by meaning (``similarity``; None when the query has no vector): the
      closest piece, then only pieces above ``min_similarity``. Each code
      keeps one place however far its pieces are from the question (a
      question that is only the code, or a form far in meaning from the
      figure asked for); more places would push out relevant pieces of
      documents that do not name the code.
    - by words, the pieces with a question word (``word_scores`` above 0),
      best first. The code's own words are left out (``question_words``):
      every one of these pieces holds them, and a serial list that repeats
      them would outrank the piece with the question's other words.
    - last, the rows nothing ranks by meaning (no vector for the query,
      or the piece not embedded with the current model yet: a new upload
      or a model change), in index order: the places left still go to the
      other documents that name the code (one place per document
      follows). Without meaning, nothing says such a piece is off topic.
    """
    ranked: list[list[_K]] = []
    sims = similarity or {}
    order = sorted((k for k in rows if k in sims), key=lambda k: -sims[k])
    if order:
        floor = min_similarity()
        ranked.append(order[:1] + [k for k in order[1:] if sims[k] >= floor])
    if word_scores:
        ranked.append(sorted(word_scores, key=lambda k: -word_scores[k]))
    unranked = [k for k in rows if k not in sims]
    if unranked:
        ranked.append(unranked)
    return ranked


# A run of letters, digits and marks: the parts ``tags.tag_key`` joins.
_CODE_PART = regex.compile(r"[\p{L}\p{M}\p{N}]+")
# Marks that add a part to a code ("NG-K8000-HY-PRO"). A slash or a dot
# next to a code often lists another one or a file name
# ("NG-K6000-HY/NG-K8000-HY", "NG-K8000-HY.pdf"): it ends the code.
_CODE_JOINERS = frozenset("-_")


def holds_code(text: str, code: str) -> bool:
    """Whether ``text`` names ``code`` on its own: its parts in a row,
    however spaced or split, starting and ending on whole words, and not
    part of a longer code joined by a dash or an underscore.
    "NG-K8000-HY" is not named in "NG-K8000-HYB", "NG-K8000-HY-PRO" or
    "NG-K8000-TP". A keyword hit for a code's words can be such a model."""
    key = code_key(code)
    folded = unicodedata.normalize("NFKC", text).casefold()
    parts = list(_CODE_PART.finditer(folded))

    def joined(a: int, b: int) -> bool:
        gap = folded[a:b]
        return bool(gap) and set(gap) <= _CODE_JOINERS

    for i, first in enumerate(parts):
        spelled = ""
        for j in range(i, len(parts)):
            spelled += parts[j].group()
            if not key.startswith(spelled):
                break
            if spelled == key:
                before = i > 0 and joined(parts[i - 1].end(), first.start())
                after = j + 1 < len(parts) and joined(
                    parts[j].end(), parts[j + 1].start()
                )
                if not before and not after:
                    return True
                break
    return False


def one_per_document(hits: Sequence[Hit], limit: int) -> list[Hit]:
    """The best hit of each document, best first, at most ``limit``. The
    pieces that hold a code are often many rows of one spreadsheet (a
    serial list); each document that names the code gets one place."""
    seen: set[UUID] = set()
    out: list[Hit] = []
    for hit in hits:
        if hit.piece.document_id in seen:
            continue
        seen.add(hit.piece.document_id)
        out.append(hit)
        if len(out) == limit:
            break
    return out


class MemoryIndex:
    """Pieces with their unit embeddings (one row each; a zero row for a
    piece with no current vector), searchable."""

    def __init__(self, pieces: Sequence[Piece], vectors: np.ndarray) -> None:
        if len(pieces) != len(vectors):
            raise ValueError("one vector per piece")
        self.pieces = list(pieces)
        self._by_place = {
            (p.document_id, p.ordinal): p for p in self.pieces if has_neighbours(p)
        }
        self._vectors = np.asarray(vectors, dtype=np.float32)
        self._has_vector = (
            np.any(self._vectors != 0, axis=1)
            if len(self.pieces)
            else np.zeros(0, dtype=bool)
        )
        self._postings: dict[str, list[tuple[int, int]]] = {}
        self._lengths = np.zeros(len(self.pieces), dtype=np.float32)
        for i, piece in enumerate(self.pieces):
            counts = Counter(terms(piece.text))
            self._lengths[i] = sum(counts.values())
            for term, tf in counts.items():
                self._postings.setdefault(term, []).append((i, tf))
        self._avg = float(self._lengths.mean()) if len(self.pieces) else 0.0
        # Each document's file name words, counted once per document
        # (``name_terms``), and how many documents' names hold each word.
        self._names: dict[UUID, frozenset[str]] = {}
        for piece in self.pieces:
            if piece.document_id not in self._names:
                self._names[piece.document_id] = frozenset(
                    name_terms(piece.document_name)
                )
        self._name_docs = Counter(t for words in self._names.values() for t in words)

    def nearby(self, piece: Piece) -> list[Piece]:
        """The pieces up to ``WINDOW_SPAN`` places before and after ``piece``
        in its document (see ``has_neighbours``)."""
        if not has_neighbours(piece):
            return []
        places = (
            (piece.document_id, piece.ordinal + step)
            for step in range(-WINDOW_SPAN, WINDOW_SPAN + 1)
            if step
        )
        return [p for place in places if (p := self._by_place.get(place))]

    def __len__(self) -> int:
        return len(self.pieces)

    def _bm25_scores(self, query: str | list[str]) -> dict[int, float]:
        n = max(len(self.pieces), MIN_IDF_PIECES)
        scores: dict[int, float] = {}
        words = query_terms(query) if isinstance(query, str) else query
        for term in words:
            postings = self._postings.get(term)
            if not postings:
                continue
            idf = math.log(1 + (n - len(postings) + 0.5) / (len(postings) + 0.5))
            for i, tf in postings:
                norm = _K1 * (1 - _B + _B * self._lengths[i] / (self._avg or 1.0))
                scores[i] = scores.get(i, 0.0) + idf * tf * (_K1 + 1) / (tf + norm)
        return scores

    def _name_scores(self, words: list[str], scores: dict[int, float]) -> None:
        """Adds to each piece in ``scores`` (pieces whose text shares a word
        with the question) the weight of the question's words its file
        name holds, by how few documents' names hold them. Only pieces the
        text already found: a name alone would rank every row of a long
        list the same."""
        n = max(len(self._names), MIN_IDF_PIECES)
        weights = {
            t: math.log(1 + (n - df + 0.5) / (df + 0.5))
            for t in words
            if (df := self._name_docs.get(t))
        }
        if not weights:
            return
        for i in scores:
            name = self._names[self.pieces[i].document_id]
            scores[i] += sum(w for t, w in weights.items() if t in name)

    def _bm25(self, query: str) -> list[int]:
        # The floor is on the text alone: a name adds to pieces whose own
        # words already found them, never lifts one that barely matched.
        scores = {i: v for i, v in self._bm25_scores(query).items() if v >= MIN_BM25}
        self._name_scores(query_terms(query), scores)
        best = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        return [i for i, _ in best[:CANDIDATES]]

    def _cosine(self, query_vector: np.ndarray | None) -> list[int]:
        if query_vector is None or not len(self.pieces):
            return []
        sims = self._vectors @ np.asarray(query_vector, dtype=np.float32)
        sims[~self._has_vector] = -np.inf
        top = np.argsort(-sims)[:CANDIDATES]
        floor = min_similarity()
        return [int(i) for i in top if sims[i] >= floor]

    def holding(
        self,
        code: str,
        query: str,
        query_vector: np.ndarray | None,
        limit: int,
    ) -> list[Hit] | None:
        """The best piece of each document that holds ``code`` (its key,
        ``tags.tag_key``, is one of their search words), at most ``limit``,
        ranked by ``query`` among those pieces only (``holding_order``).
        None when no piece holds the code. A code is often named in a short
        table or form whose meaning is far from the question, so among all
        pieces it would rank below pieces about other models. A longer code
        also holds the key ("NG-K8000-HY-PRO" gives "ngk8000hy"): only the
        pieces that name the code itself count (``holds_code``)."""
        rows = [
            i
            for i, _ in self._postings.get(code_key(code), ())
            if holds_code(self.pieces[i].text, code)
        ]
        if not rows:
            return None
        words = question_words(query, code)
        sims: dict[int, float] = {}
        if query_vector is not None:
            values = self._vectors[rows] @ np.asarray(query_vector, dtype=np.float32)
            sims = {
                i: float(v)
                for i, v, has in zip(rows, values, self._has_vector[rows])
                if has
            }
        scores = self._bm25_scores(words)
        ranked = holding_order(
            rows,
            sims if query_vector is not None else None,
            {i: scores[i] for i in rows if scores.get(i, 0.0) > 0},
        )
        by_index = {self.pieces[i].id: self.pieces[i] for i in rows}
        fused = fuse([[self.pieces[i].id for i in r] for r in ranked], len(rows))
        return one_per_document(
            [Hit(by_index[pid], score) for pid, score in fused], limit
        )

    def search(
        self, query: str, query_vector: np.ndarray | None, limit: int
    ) -> list[Hit]:
        """The best ``limit`` pieces for ``query``. With no vector (the
        embedding API failed or is not set up), keyword search alone."""
        by_id = {p.id: p for p in self.pieces}
        ranked = [
            [self.pieces[i].id for i in self._cosine(query_vector)],
            [self.pieces[i].id for i in self._bm25(query)],
        ]
        return [Hit(by_id[pid], score) for pid, score in fuse(ranked, limit)]
