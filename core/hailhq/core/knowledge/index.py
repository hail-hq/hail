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
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

import numpy as np
from hailhq.core.config import settings
from hailhq.core.knowledge.text import TARGET_PIECE_TOKENS, query_terms, terms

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
    "fuse",
    "has_neighbours",
    "min_similarity",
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

    def _bm25(self, query: str) -> list[int]:
        n = max(len(self.pieces), MIN_IDF_PIECES)
        scores: dict[int, float] = {}
        for term in query_terms(query):
            postings = self._postings.get(term)
            if not postings:
                continue
            idf = math.log(1 + (n - len(postings) + 0.5) / (len(postings) + 0.5))
            for i, tf in postings:
                norm = _K1 * (1 - _B + _B * self._lengths[i] / (self._avg or 1.0))
                scores[i] = scores.get(i, 0.0) + idf * tf * (_K1 + 1) / (tf + norm)
        best = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        return [i for i, s in best[:CANDIDATES] if s >= MIN_BM25]

    def _cosine(self, query_vector: np.ndarray | None) -> list[int]:
        if query_vector is None or not len(self.pieces):
            return []
        sims = self._vectors @ np.asarray(query_vector, dtype=np.float32)
        sims[~self._has_vector] = -np.inf
        top = np.argsort(-sims)[:CANDIDATES]
        floor = min_similarity()
        return [int(i) for i in top if sims[i] >= floor]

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
