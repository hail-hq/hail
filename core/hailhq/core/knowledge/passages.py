"""The passages a text or email agent reads for a message, in SQL.

``reply_pieces`` is one path for every reader of a written message: the
text and email agents (``hailhq.voicebot.knowledge.reply_knowledge``) and
``POST /v1/knowledge/search``, so the console's "Try a question" shows the
same pieces an agent gets. The path:

* ``worth_searching``: a filler message ("okay, thanks") is not searched.
* Hybrid search (``search.search_pieces``) for the ``REPLY_PIECES`` best
  pieces.
* The closest product codes (``CodeSearch``): a code said in full, or the
  one a misheard code most likely meant, puts the best pieces that hold it
  first (at most ``CODE_PIECES``).
* The text around the best hit, and around the best code piece the
  question also found, is read with it (``around_best``, ``read_windows``).

Calls search the same way in memory (``hailhq.voicebot.knowledge``), and
use the helpers here for the code step and the windows. Every step after
the search fails open: a failed code or window lookup is logged and the
pieces found so far are kept.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

import numpy as np
from hailhq.core.db import session_scope
from hailhq.core.knowledge.codes import CodeBook, load_code_book
from hailhq.core.knowledge.embed import Embedder, EmbeddingUnavailable, get_embedder
from hailhq.core.knowledge.index import (
    CANDIDATES,
    WINDOW_SPAN,
    Hit,
    Piece,
    has_neighbours,
    holds_code,
    one_per_document,
    window,
)
from hailhq.core.knowledge.rerank import POOL, reranked
from hailhq.core.knowledge.search import (
    holding_pieces,
    nearby_pieces,
    search_pieces,
)
from hailhq.core.knowledge.text import query_terms, terms

__all__ = [
    "CODE_PIECES",
    "QUERY_CHARS",
    "REPLY_PIECES",
    "CodeSearch",
    "Vector",
    "around_best",
    "arrange",
    "code_for",
    "naming",
    "nearest_first",
    "query_vector",
    "read_windows",
    "reply_pieces",
    "sql_holding",
    "sql_window",
    "take_turns",
    "within",
    "without",
    "worth_searching",
]

logger = logging.getLogger(__name__)

# Pieces added to a text or email reply, which has more time.
REPLY_PIECES = 5

# Pieces put first for a code said in full, or else the closest code when a
# code matched none: the best piece of each document that holds the code,
# ranked by the question (``MemoryIndex.holding``). A code named on a short
# form or table ranks far below the data sheets of other models by meaning
# alone; each document naming it is another source on that model.
CODE_PIECES = 3

# The most of a message used as the search question.
QUERY_CHARS = 1000

# Words that make up filler turns ("okay, thank you", "no, that's all"). A
# message made only of these is not searched. A few of the most spoken
# languages.
# Written as people say them; folded the way search words are (accents
# off, lower case, "that's" is "that" and "s").
_FILLER = frozenset(
    terms("""yes yeah yep no nope ok okay alright right sure fine good great
        thanks thank-you you very much so please hello hi hey bye goodbye
        that's all it is oh ah um uh uh-huh mm-hmm hmm perfect i see got too
        have a nice day i'm we're you're i've i'll i'd don't sorry pardon
        excuse me let think umm mhm hm eh huh
        sì grazie mille prego va bene perfetto ciao
        sí gracias muchas muy bien vale bueno claro adiós hola
        oui non merci beaucoup très bien d'accord bon salut
        ja nein danke dank vielen schön bitte gut genau tschüss hallo
        sim não obrigado obrigada muito tudo bem tchau olá""")
)

# Words that only hold the line or ask for a repeat ("one second", "wait,
# what?", "¿Qué?"). A turn whose other words are all filler is not
# searched; in any other turn they count as words ("Wait times").
_HOLD = frozenset(
    terms(
        "one second sec wait really moment hold on hang just bear with give "
        "what was qué quoi cosa quê como wie"
    )
)

# Latin, full-width, Spanish, Arabic, Greek and Armenian marks. Greek
# writes its question mark as ";" (U+037E normalizes to it), so ";" counts
# only in Greek text.
_QUESTION_MARKS = "?？¿؟\u037e՞"


def _strip_punctuation(word: str) -> str:
    """``word`` without leading or trailing punctuation, in any script
    (Unicode category P*)."""
    start, end = 0, len(word)
    while start < end and unicodedata.category(word[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(word[end - 1]).startswith("P"):
        end -= 1
    return word[start:end]


def _asks(text: str) -> bool:
    return any(q in text for q in _QUESTION_MARKS) or (
        ";" in text and any("GREEK" in unicodedata.name(c, "") for c in text)
    )


def _lone_digit(word: str) -> bool:
    return len(word) == 1 and word.isdigit()


def worth_searching(text: str, *, call: bool = False) -> bool:
    """Whether a message is worth a search. Any ID (a word with a digit) is;
    a message of only filler and hold words ("okay, thank you", "I'm fine",
    "Wait, what?", "One second") is not. Any message with a question mark
    is ("Price?", "价格？"). Otherwise a text, an email or a typed search
    needs one word that is not filler ("warranty", a code of letters
    only), and a call turn two non-filler words or three spoken words."""
    # A lone digit is no ID: speech recognition writes "one second" as
    # "1 second". Dropped before query_terms joins it to its neighbour. A
    # digit next to another lone digit stays: a number read digit by digit
    # ("4 7 2 9") is an ID.
    # It still counts as a word next to one that means something ("error
    # 5", "page 4").
    split = text.split()
    lone = [_lone_digit(_strip_punctuation(w)) for w in split]
    kept = [
        not lone[i] or (i > 0 and lone[i - 1]) or (i + 1 < len(lone) and lone[i + 1])
        for i in range(len(split))
    ]
    dropped = kept.count(False)
    words = query_terms(" ".join(w for w, k in zip(split, kept) if k))
    if any(any(c.isdigit() for c in w) for w in words):
        return True
    meaning = [w for w in words if w not in _FILLER]
    if all(w in _HOLD for w in meaning):
        return False
    if _asks(text):
        return True
    if not call:
        # A written word is meant: one keyword, or a code of letters only
        # (a unit serial such as "QXRTVMPLZB"), is worth a search.
        return True
    spoken = [w for w in text.split() if any(c.isalnum() for c in w)]
    return len(meaning) + dropped >= 2 or len(spoken) >= 3


def without(first: list[Hit], rest: list[Hit]) -> list[Hit]:
    """``rest`` without the pieces already in ``first``."""
    seen = {h.piece.id for h in first}
    return [h for h in rest if h.piece.id not in seen]


def within(
    hits: list[Hit], chars: int, order: list[Hit], always: list[Hit] | None = None
) -> list[Hit]:
    """``hits`` cut to about ``chars`` characters of text, still in reading
    order. The pieces in ``always`` are kept whatever their size, and use up
    the room first. ``order`` says which to keep next: while they fit, and
    its first piece in any case when ``always`` is empty. A piece too long
    for the room left is passed over, and a shorter one after it can still
    fit."""
    must = {h.piece.id: len(h.piece.text) for h in always or []}
    kept: set[UUID] = set(must)
    room = chars - sum(must.values())
    for hit in order:
        size = len(hit.piece.text)
        if hit.piece.id not in kept and (not kept or size <= room):
            kept.add(hit.piece.id)
            room -= size
    return [h for h in hits if h.piece.id in kept]


def nearest_first(hits: list[Hit], centres: list[Hit]) -> list[Hit]:
    """``hits`` (from ``read_windows``) in the order to keep them when the
    text is cut (``within``): the text around each of ``centres`` in turn,
    the closest piece first, then the other hits. A window reads in
    document order, so a cut in that order would keep a far piece before
    the best one and drop the piece right after it. A piece near two centres
    of one document counts for the closer one."""

    def place(hit: Hit) -> tuple[int, int]:
        near: list[tuple[int, int]] = []
        for turn, centre in enumerate(centres):
            a, b = hit.piece, centre.piece
            if a.id == b.id:
                return turn, 0
            if (
                a.document_id == b.document_id
                and has_neighbours(a)
                and has_neighbours(b)
                and abs(a.ordinal - b.ordinal) <= WINDOW_SPAN
            ):
                near.append((abs(a.ordinal - b.ordinal), turn))
        if not near:
            return len(centres), 0
        distance, turn = min(near)
        return turn, distance

    return sorted(hits, key=place)


def around_best(
    found: list[Hit], hits: list[Hit], limit: int
) -> tuple[list[Hit], int, list[Hit]]:
    """The hits to read after the code pieces ``found``, how many of them
    to keep, and the pieces to read with the text around them
    (``read_windows``). The text around the best hit is always read. With
    code pieces, the text around the best of them that the question's own
    search also found is read too, first: a misheard code can rank another
    product's file first for the caller's words, and a data sheet's other
    figures sit in the pieces around the one that matched. Reading both
    keeps the best hit's text when a code was guessed on a turn about
    something else. A code piece the question did not find, or with no
    text around it (a spreadsheet row), adds no window."""
    rest = without(found, hits)
    # The question's rank decides, not ``found``'s order: ``found`` takes
    # turns between the codes a turn names, so its first piece can be a
    # code the question ranks below another.
    code_hits = {f.piece.id: f for f in found}
    centre = next(
        (
            code_hits[h.piece.id]
            for h in hits
            if h.piece.id in code_hits and has_neighbours(h.piece)
        ),
        None,
    )
    centres = [c for c in (centre, *hits[:1]) if c is not None]
    if len(centres) == 2 and centres[0].piece.id == centres[1].piece.id:
        centres = centres[:1]
    # Never negative: a slice ``hits[:-1]`` would keep hits, not none.
    return rest, max(0, limit - len(found)), centres


async def read_windows(
    hits: list[Hit],
    limit: int,
    centres: list[Hit],
    nearby: Callable[[Piece], Awaitable[Sequence[Piece]]],
) -> list[Hit]:
    """Each of ``centres`` read with the text around it (``index.window``),
    in that order, then the first ``limit`` of ``hits`` not read already.
    The windows add to the ``limit`` hits and replace none of them; their
    pieces take their centre's score. The nearby pieces of every centre are
    asked for at once, so a second window adds no lookup time to the turn.
    Fails open: a centre whose nearby pieces fail is read alone (logged)."""
    results = await asyncio.gather(
        *(nearby(c.piece) for c in centres), return_exceptions=True
    )
    lead: list[Hit] = []
    seen: set[UUID] = set()
    for centre, around in zip(centres, results, strict=True):
        if isinstance(around, BaseException):
            if not isinstance(around, Exception):
                raise around
            logger.warning(
                "knowledge: nearby pieces failed (%s)", type(around).__name__
            )
            around = []
        for piece in window(centre.piece, around):
            if piece.id not in seen:
                seen.add(piece.id)
                lead.append(Hit(piece, centre.score))
    return [*lead, *(h for h in hits[:limit] if h.piece.id not in seen)]


class Vector(enum.Enum):
    """A text not embedded yet: ``CodeSearch.closest`` (and a call's
    ``CallKnowledge._closest``) embeds it when a code needs
    it. A None vector is a request that failed or timed out, not sent
    again."""

    LATER = "later"


def code_for(book: CodeBook, text: str) -> tuple[list[str], list[str]]:
    """The closest codes to offer for ``text``, and the codes whose pieces
    go first: the ones ``text`` names in full, the one named last first
    (``CodeBook.named``), then the closest one, at most ``CODE_PIECES``."""
    codes = book.closest(text)
    # The closest code too, when one was misheard: the model offers it, and
    # its pieces answer when the caller says yes.
    holds = list(dict.fromkeys([*book.named(text), *codes[:1]]))
    return codes, holds[:CODE_PIECES]


def take_turns(lists: list[list[Hit]], limit: int) -> list[Hit]:
    """The pieces of each code in turn, best first, at most ``limit``: a
    question about two models gets pieces of both, even when one catalog
    names both (each list has one place per document already). A piece
    that names both codes is read once."""
    seen: set[UUID] = set()
    out: list[Hit] = []
    for rank in range(max((len(hits) for hits in lists), default=0)):
        for hits in lists:
            if rank >= len(hits) or hits[rank].piece.id in seen:
                continue
            seen.add(hits[rank].piece.id)
            out.append(hits[rank])
            if len(out) == limit:
                return out
    return out


def naming(hits: list[Hit], code: str) -> list[Hit]:
    """The keyword ``hits`` for ``code``'s words that name the code, one
    place per document, at most ``CODE_PIECES``. Other models that share
    most of its words are left out: they would go first as its pieces."""
    return one_per_document(
        [h for h in hits if holds_code(h.piece.text, code)], CODE_PIECES
    )


async def query_vector(embedder: Embedder | None, query: str) -> np.ndarray | None:
    """The query's vector, or None (keyword search) when the embedding API
    is not set up or fails (logged)."""
    if embedder is None:
        return None
    try:
        return await embedder.embed_query(query)
    except Exception as exc:
        logger.warning(
            "knowledge: embedding API failed (%s); keyword search",
            exc if isinstance(exc, EmbeddingUnavailable) else type(exc).__name__,
        )
        return None


async def sql_holding(
    organization_id: UUID,
    code: str,
    text: str,
    vector: np.ndarray | None,
    model: str | None,
) -> list[Hit]:
    """As ``CallKnowledge._holding``, in SQL."""
    async with session_scope() as db:
        found = await holding_pieces(
            db, organization_id, code, text, vector, CODE_PIECES, model=model
        )
        if found is None:
            found = naming(
                await search_pieces(db, organization_id, code, None, CANDIDATES),
                code,
            )
    return found


async def sql_window(
    organization_id: UUID, hits: list[Hit], limit: int, centres: list[Hit]
) -> list[Hit]:
    """As ``CallKnowledge._with_window``, in SQL."""

    async def nearby(piece: Piece) -> Sequence[Piece]:
        async with session_scope() as db:
            return await nearby_pieces(db, organization_id, piece)

    return await read_windows(hits, limit, centres, nearby)


class CodeSearch:
    """The closest codes and their pieces for one text or email reply, in
    SQL: the workspace's codes are read once (``CallKnowledge._closest``
    does the same on a call). Never raises."""

    def __init__(self, organization_id: UUID) -> None:
        self.organization_id = organization_id
        self._codes: CodeBook | None = None

    async def closest(
        self, text: str, vector: np.ndarray | None | Vector = Vector.LATER
    ) -> tuple[list[str], list[Hit]]:
        """As ``CallKnowledge._closest``, in SQL: the workspace's codes are
        read once per reply. Fails open: on an error, none (logged)."""
        try:
            async with session_scope() as db:
                if self._codes is None:
                    self._codes = await load_code_book(db, self.organization_id)
            if not self._codes:
                return [], []
            codes, holds = await asyncio.to_thread(code_for, self._codes, text)
        except Exception as exc:
            logger.warning("knowledge: closest codes failed (%s)", type(exc).__name__)
            return [], []
        if not holds:
            return codes, []
        try:
            embedder = get_embedder()
            if vector is Vector.LATER:
                vector = await query_vector(embedder, text)
            model = embedder.model if embedder else None
            # As on calls: each code on its own session, at once.
            lists = await asyncio.gather(
                *(
                    sql_holding(self.organization_id, code, text, vector, model)
                    for code in holds
                )
            )
            found = take_turns(lists, CODE_PIECES)
        except Exception as exc:
            # As on calls: the suggestions stay.
            logger.warning("knowledge: code pieces failed (%s)", type(exc).__name__)
            return codes, []
        return codes, found


async def arrange(
    search: CodeSearch | None,
    organization_id: UUID,
    text: str,
    hits: list[Hit],
    limit: int,
    vector: np.ndarray | None | Vector = Vector.LATER,
) -> tuple[list[str], list[Hit]]:
    """As ``CallKnowledge._arrange``, in SQL. The closest codes come from
    ``search`` (the reply has the search_knowledge tool, or the console
    asks). ``vector`` is
    ``text``'s, when already asked for."""
    codes, found = await search.closest(text, vector) if search else ([], [])
    rest = await sql_window(organization_id, *around_best(found, hits, limit))
    # A code piece can sit next to the best hit: it is read once.
    return codes, [*found, *without(found, rest)]


async def reply_pieces(
    organization_id: UUID,
    message: str,
    *,
    codes: CodeSearch | None,
    limit: int = REPLY_PIECES,
) -> tuple[list[str], list[Hit]] | None:
    """The closest codes and the pieces a text or email agent reads for
    ``message``, best first, or None when the message is not worth a
    search (filler). Keyword search alone when the embedding API fails
    (logged). ``codes`` gives the code step (the reply has the
    search_knowledge tool); without it no code is looked up. ``limit`` is
    how many search hits are read; the code pieces take the first of those
    places (``around_best``) and the windows come on top, so more pieces can
    come back. Raises when
    the search itself fails: each caller decides what that means."""
    query = message.strip()[:QUERY_CHARS]
    if not worth_searching(query):
        return None
    embedder = get_embedder()
    vector = await query_vector(embedder, query)
    async with session_scope() as db:
        hits = await search_pieces(
            db,
            organization_id,
            query,
            vector,
            POOL,
            model=embedder.model if embedder else None,
        )
    hits = await reranked(query, hits, limit)
    return await arrange(codes, organization_id, query, hits, limit, vector)
