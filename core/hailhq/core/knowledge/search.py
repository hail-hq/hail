"""Hybrid search in SQL: pgvector plus Postgres full text, fused by rank.

Used by ``POST /v1/knowledge/search``, the text and email reply agents, and
calls whose workspace is too large to hold in memory
(``access.MEMORY_MAX_PIECES``). Same shape as the in-memory search
(``index``):

* Meaning: the ``CANDIDATES`` nearest pieces by cosine distance
  (``<=>``) among those embedded by the current model, kept when the
  similarity clears ``index.min_similarity``. The HNSW index
  (``knowledge_pieces_embedding_idx``) filters after its scan, so the
  statement turns on pgvector 0.8.0's ``hnsw.iterative_scan``: the scan
  goes on until enough rows pass the organization and model filters. It
  gives up after ``hnsw.max_scan_tuples`` rows, so when another workspace's
  long files fill the scan, the workspace's own pieces are compared one by
  one instead (``_NEAREST_EXACT``).
  Pieces with no current vector (just added, or of an earlier model) are
  found by words only.
* Words: ``knowledge_pieces.terms`` holds each piece's ``text.terms`` as
  lexemes (``array_to_tsvector``: no parser, so Chinese bigrams and IDs
  are kept as they are). A piece scores the sum of the inverse document
  frequency (the BM25 idf, counting at least ``index.MIN_IDF_PIECES``
  pieces) of the question's words it holds, plus the idf among documents
  of the words its file name holds (``knowledge_documents.name_terms``,
  ``text.name_terms``: once per document, so a long list's name stays
  rare); kept when it clears ``MIN_KEYWORD_SCORE``.
* The two lists are merged with reciprocal rank fusion (``index.fuse``).

Every statement filters on the organization id.
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import numpy as np
from hailhq.core.knowledge.embed import DIMS
from hailhq.core.knowledge.index import (
    CANDIDATES,
    MIN_IDF_PIECES,
    WINDOW_SPAN,
    Hit,
    Piece,
    code_key,
    fuse,
    has_neighbours,
    holding_order,
    holds_code,
    min_similarity,
    question_words,
)
from hailhq.core.knowledge.text import query_terms
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "HOLDING_CANDIDATES",
    "MIN_KEYWORD_SCORE",
    "holding_pieces",
    "nearby_pieces",
    "search_pieces",
    "vector_literal",
]

# About one fairly rare word in common (no term counts in SQL).
MIN_KEYWORD_SCORE = 1.5

# strict_order: results stay in exact distance order.
_ITERATIVE_SCAN = text("SET LOCAL hnsw.iterative_scan = strict_order")

_NEAREST = text(f"""
    SELECT id, 1 - (embedding <=> CAST(:vector AS halfvec({DIMS}))) AS similarity
    FROM knowledge_pieces
    WHERE organization_id = :org AND embedding_model = :model
    ORDER BY embedding <=> CAST(:vector AS halfvec({DIMS}))
    LIMIT :limit
    """)

# The same with no vector index (OFFSET 0 keeps the planner from merging the
# subquery into the sort).
_NEAREST_EXACT = text(f"""
    SELECT id, 1 - (embedding <=> CAST(:vector AS halfvec({DIMS}))) AS similarity
    FROM (
        SELECT id, embedding FROM knowledge_pieces
        WHERE organization_id = :org AND embedding_model = :model
        OFFSET 0
    ) AS own
    ORDER BY embedding <=> CAST(:vector AS halfvec({DIMS}))
    LIMIT :limit
    """)

# MATERIALIZED: each word is counted once. Without it Postgres counts the word
# again, across every workspace, for each piece that holds it.
_KEYWORDS = text("""
    WITH q AS (
        SELECT CAST(quote_literal(t) AS tsquery) AS tq
        FROM unnest(CAST(:terms AS text[])) AS t
    ),
    total AS (
        SELECT greatest(count(*), :min_pieces) AS n
        FROM knowledge_pieces WHERE organization_id = :org
    ),
    df AS MATERIALIZED (
        SELECT q.tq, (
            SELECT count(*) FROM knowledge_pieces p
            WHERE p.organization_id = :org AND p.terms @@ q.tq
        ) AS n
        FROM q
    ),
    -- Ready documents only, as ``MemoryIndex`` counts the documents that
    -- have pieces: a held or failed file never makes a name word common.
    docs AS (
        SELECT greatest(count(*), :min_pieces) AS n
        FROM knowledge_documents
        WHERE organization_id = :org AND status = 'ready'
    ),
    -- MATERIALIZED, like df: counted once per word.
    name_df AS MATERIALIZED (
        SELECT q.tq, (
            SELECT count(*) FROM knowledge_documents d
            WHERE d.organization_id = :org AND d.status = 'ready'
              AND d.name_terms @@ q.tq
        ) AS n
        FROM q
    ),
    found AS (
        SELECT p.id, p.document_id,
               sum(ln(1 + (total.n - df.n + 0.5) / (df.n + 0.5))) AS score
        FROM knowledge_pieces p
        JOIN df ON df.n > 0 AND p.terms @@ df.tq
        CROSS JOIN total
        WHERE p.organization_id = :org
        GROUP BY p.id, p.document_id
        -- The floor is on the text alone: a name adds to pieces whose own
        -- words already found them.
        HAVING sum(ln(1 + (total.n - df.n + 0.5) / (df.n + 0.5))) >= :floor
    ),
    -- Once per document, not once per found piece: a long list can find
    -- thousands of pieces.
    name_score AS (
        SELECT d.id AS document_id,
               sum(ln(1 + (docs.n - name_df.n + 0.5) / (name_df.n + 0.5))) AS score
        FROM knowledge_documents d
        JOIN name_df ON name_df.n > 0 AND d.name_terms @@ name_df.tq
        CROSS JOIN docs
        WHERE d.organization_id = :org
        GROUP BY d.id
    )
    SELECT found.id, found.score + coalesce(name_score.score, 0) AS score
    FROM found
    LEFT JOIN name_score ON name_score.document_id = found.document_id
    ORDER BY score DESC
    LIMIT :limit
    """)

# Pieces that hold a code, read for ``holding_pieces``: a code is named on a
# few pages, but a serial list can repeat it in many rows. Each list
# (meaning, words) reads at most this many, best first.
HOLDING_CANDIDATES = 200
# Ranked pieces whose text ``holding_pieces`` reads at once, to keep only
# the ones that name the code.
_HOLDING_READ = 32

# The pieces that hold a code, in document order (``holding_order``): the
# first piece of every document, then the second of every document, and so
# on, so a long serial list does not take every row of the limit. A later
# piece still comes: a document's first holder can name only a longer code
# ("NG-K8000-HY-PRO"), and ``holds_code`` then reads its next one.
_HOLDING = text("""
    SELECT id, document_id FROM (
        SELECT id, document_id, row_number() OVER (
            PARTITION BY document_id ORDER BY ordinal, csv_row
        ) AS nth
        FROM knowledge_pieces
        WHERE organization_id = :org
          AND terms @@ CAST(quote_literal(:term) AS tsquery)
    ) AS holding
    ORDER BY nth, document_id
    LIMIT :limit
    """)

# The pieces that hold the code, compared with the question one by one: the
# subquery (OFFSET 0 keeps the planner from merging it) is read by the
# words index, so the vector index never filters them out after its scan.

_HOLDING_NEAREST = text(f"""
    SELECT id, document_id,
        1 - (embedding <=> CAST(:vector AS halfvec({DIMS}))) AS similarity
    FROM (
        SELECT id, document_id, embedding FROM knowledge_pieces
        WHERE organization_id = :org AND embedding_model = :model
          AND terms @@ CAST(quote_literal(:term) AS tsquery)
        OFFSET 0
    ) AS holding
    ORDER BY embedding <=> CAST(:vector AS halfvec({DIMS}))
    LIMIT :limit
    """)

_HOLDING_KEYWORDS = text("""
    WITH q AS (
        SELECT CAST(quote_literal(t) AS tsquery) AS tq
        FROM unnest(CAST(:terms AS text[])) AS t
    ),
    total AS (
        SELECT greatest(count(*), :min_pieces) AS n
        FROM knowledge_pieces WHERE organization_id = :org
    ),
    df AS MATERIALIZED (
        SELECT q.tq, (
            SELECT count(*) FROM knowledge_pieces p
            WHERE p.organization_id = :org AND p.terms @@ q.tq
        ) AS n
        FROM q
    ),
    holding AS (
        SELECT id, document_id, terms FROM knowledge_pieces
        WHERE organization_id = :org
          AND terms @@ CAST(quote_literal(:term) AS tsquery)
    )
    SELECT h.id, h.document_id, sum(ln(1 + (total.n - df.n + 0.5) / (df.n + 0.5))) AS score
    FROM holding h
    CROSS JOIN total
    JOIN df ON df.n > 0 AND h.terms @@ df.tq
    GROUP BY h.id, h.document_id
    ORDER BY score DESC, h.id
    LIMIT :limit
    """)

_PIECES = text("""
    SELECT p.id, p.document_id, d.name, p.text, p.page, p.csv_row, p.ordinal
    FROM knowledge_pieces p
    JOIN knowledge_documents d ON d.id = p.document_id
    WHERE p.organization_id = :org
      AND d.organization_id = :org
      AND p.id = ANY(CAST(:ids AS uuid[]))
    """)

_NEARBY = text("""
    SELECT p.id, p.document_id, d.name, p.text, p.page, p.csv_row, p.ordinal
    FROM knowledge_pieces p
    JOIN knowledge_documents d ON d.id = p.document_id
    WHERE p.organization_id = :org
      AND d.organization_id = :org
      AND p.document_id = :document
      AND p.ordinal BETWEEN CAST(:ordinal AS integer) - CAST(:span AS integer)
          AND CAST(:ordinal AS integer) + CAST(:span AS integer)
      AND p.ordinal <> CAST(:ordinal AS integer)
      AND p.csv_row IS NULL
    """)


def _piece(row) -> Piece:
    return Piece(
        id=row.id,
        document_id=row.document_id,
        document_name=row.name,
        text=row.text,
        page=row.page,
        csv_row=row.csv_row,
        ordinal=row.ordinal,
    )


def vector_literal(vector: Sequence[float] | np.ndarray) -> str:
    """pgvector's text form of a vector."""
    return "[" + ",".join(f"{float(x):.7g}" for x in vector) + "]"


async def search_pieces(
    db: AsyncSession,
    organization_id: UUID,
    query: str,
    query_vector: np.ndarray | None,
    limit: int,
    *,
    model: str | None = None,
) -> list[Hit]:
    """The workspace's best ``limit`` pieces for ``query``. ``query_vector``
    was made by ``model`` and is compared only with pieces of that model.
    With no vector (the embedding API failed or is not set up), keyword
    search alone."""
    ranked: list[list[UUID]] = []
    if query_vector is not None and model:
        await db.execute(_ITERATIVE_SCAN)
        params = {
            "vector": vector_literal(query_vector),
            "org": organization_id,
            "model": model,
            "limit": CANDIDATES,
        }
        rows = (await db.execute(_NEAREST, params)).all()
        if len(rows) < CANDIDATES:
            # The workspace has few pieces, or the scan gave up before it found
            # them.
            rows = (await db.execute(_NEAREST_EXACT, params)).all()
        floor = min_similarity()
        ranked.append([r.id for r in rows if r.similarity >= floor])
    words = query_terms(query)
    if words:
        rows = await db.execute(
            _KEYWORDS,
            {
                "terms": words,
                "org": organization_id,
                "limit": CANDIDATES,
                "min_pieces": MIN_IDF_PIECES,
                "floor": MIN_KEYWORD_SCORE,
            },
        )
        ranked.append([r.id for r in rows])
    best = fuse(ranked, limit)
    if not best:
        return []
    rows = await db.execute(
        _PIECES, {"org": organization_id, "ids": [pid for pid, _ in best]}
    )
    pieces = {r.id: _piece(r) for r in rows}
    return [Hit(pieces[pid], score) for pid, score in best if pid in pieces]


async def holding_pieces(
    db: AsyncSession,
    organization_id: UUID,
    code: str,
    query: str,
    query_vector: np.ndarray | None,
    limit: int,
    *,
    model: str | None = None,
) -> list[Hit] | None:
    """As ``MemoryIndex.holding``, in SQL: the best piece of each document
    that holds ``code``, ranked by ``query`` among those pieces only
    (``holding_order``). None when no piece holds the code."""
    term = code_key(code)
    rows = await db.execute(
        _HOLDING, {"org": organization_id, "term": term, "limit": HOLDING_CANDIDATES}
    )
    # Each read piece's document: one place per document, decided before
    # any text is read (a serial list can hold the code in hundreds of rows).
    document_of = {r.id: r.document_id for r in rows}
    holders = list(document_of)
    if not holders:
        return None
    similarity: dict[UUID, float] | None = None
    if query_vector is not None and model:
        rows = await db.execute(
            _HOLDING_NEAREST,
            {
                "vector": vector_literal(query_vector),
                "org": organization_id,
                "model": model,
                "term": term,
                "limit": HOLDING_CANDIDATES,
            },
        )
        similarity = {}
        for r in rows:
            similarity[r.id] = float(r.similarity)
            document_of[r.id] = r.document_id
    words = question_words(query, code)
    word_scores: dict[UUID, float] = {}
    if words:
        rows = await db.execute(
            _HOLDING_KEYWORDS,
            {
                "terms": words,
                "term": term,
                "org": organization_id,
                "limit": HOLDING_CANDIDATES,
                "min_pieces": MIN_IDF_PIECES,
            },
        )
        for r in rows:
            if r.score > 0:
                word_scores[r.id] = float(r.score)
                document_of[r.id] = r.document_id
    # The nearest pieces can lie past the first HOLDING_CANDIDATES in
    # document order (a long serial list first): rank them all.
    known = set(holders)
    rows = [*holders, *(k for k in (similarity or {}) if k not in known)]
    ranked = holding_order(rows, similarity, word_scores)
    fused = fuse(ranked, HOLDING_CANDIDATES)
    if not fused:
        return []
    # A longer code also holds the key ("NG-K8000-HY-PRO" gives
    # "ngk8000hy"): read the text, best first, a batch at a time, and keep
    # only the pieces that name the code itself (``holds_code``).
    order = [(pid, score) for pid, score in fused if pid in document_of]
    seen: set[UUID] = set()
    kept: list[Hit] = []
    for start in range(0, len(order), _HOLDING_READ):
        batch = [
            (pid, score)
            for pid, score in order[start : start + _HOLDING_READ]
            if document_of[pid] not in seen
        ]
        if not batch:
            continue
        rows = await db.execute(
            _PIECES, {"org": organization_id, "ids": [pid for pid, _ in batch]}
        )
        pieces = {r.id: _piece(r) for r in rows}
        for pid, score in batch:
            piece = pieces.get(pid)
            if (
                piece is None
                or piece.document_id in seen
                or not holds_code(piece.text, code)
            ):
                continue
            seen.add(piece.document_id)
            kept.append(Hit(piece, score))
            if len(kept) == limit:
                return kept
    return kept


async def nearby_pieces(
    db: AsyncSession, organization_id: UUID, piece: Piece
) -> list[Piece]:
    """As ``MemoryIndex.nearby``, in SQL."""
    if not has_neighbours(piece):
        return []
    rows = await db.execute(
        _NEARBY,
        {
            "org": organization_id,
            "document": piece.document_id,
            "ordinal": piece.ordinal,
            "span": WINDOW_SPAN,
        },
    )
    return [_piece(r) for r in rows]
