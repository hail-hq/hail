"""The knowledge base during a call: load once, search every turn.

When a call starts, ``CallKnowledge.start`` checks in the database that the
agent has ``knowledge`` on and that its workspace has the knowledge base
turned on (never trusting the dispatch metadata), then loads the
workspace's pieces and the vectors of the configured embedding model, in
the background while the greeting plays. A workspace with more than
``access.MEMORY_MAX_PIECES`` pieces is searched in SQL instead of memory.

On each caller turn ``SpeechSanitizingAgent.llm_node`` asks ``context_for``
with the caller's last ``CALL_TURNS`` sentences joined (``recent_user_text``:
a code said over two sentences is searched whole), before the model call:
hybrid search (cosine + BM25, fused by rank) and the top ``CALL_PIECES``
pieces, wrapped as untrusted reference material
(``prompts.knowledge_section``), are added to that one model call only, so
pieces never pile up in the chat history. When a code in those sentences
matches none in the files, the closest serial IDs (``knowledge.codes``) are
added too, with the pieces of the closest one. A turn never waits for the
load: until it ends, turns go without the knowledge base.

The agent can also search by itself (``search_knowledge``): several
variations of a question in one tool call, each searched like a turn.
``CallKnowledge.searcher`` gives the tool its search once the access check
passes; texts and email get ``ReplySearch``. Both cap the searches
(``CALL_MAX_SEARCHES`` and ``TURN_MAX_SEARCHES`` on a call,
``REPLY_MAX_SEARCHES`` per text or email reply) and answer a repeated query
from memory.

The question's vector comes from the hosted embedding API (0.2 to 0.5 s).
LiveKit's preemptive generation (on by default) runs ``llm_node`` on the
caller's words as soon as the speech-to-text has them, while the session
still waits to confirm the end of the turn, so the request starts during
that wait. Each request runs in its own task, keyed by the text
(``_vector_for``): a cancelled early reply does not cancel it, and the
confirmed turn with the same words reuses it; other words get a new
request. A turn waits at most ``CALL_EMBED_WAIT`` for it, then searches by
keywords alone.

Fails open: any error in the load, the embedding API or a search logs a
warning (no text, no names) and the call goes on, with keyword search or
without passages.

Once the access check passes, a caller turn with no passage (nothing
found, nothing worth searching, the pieces still loading, a failed load or
a failed search) gets ``prompts.KNOWLEDGE_NO_MATCH`` instead, so the model
never fills the gap with made-up facts. Texts and email replies do the
same. A turn with no caller text (the greeting) gets nothing.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import UUID

import numpy as np
from hailhq.core.agent_tools.search_knowledge import SPEC as SEARCH_KNOWLEDGE
from hailhq.core.agent_tools.spec import Refusal
from hailhq.core.db import session_scope
from hailhq.core.knowledge.access import MEMORY_MAX_PIECES, agent_uses_knowledge
from hailhq.core.knowledge.codes import CodeBook, load_code_book
from hailhq.core.knowledge.embed import (
    DIMS,
    QUERY_TIMEOUT,
    Embedder,
    EmbeddingUnavailable,
    get_embedder,
)
from hailhq.core.knowledge.index import (
    CANDIDATES,
    Hit,
    MemoryIndex,
    Piece,
    fuse,
    has_neighbours,
    holds_code,
    one_per_document,
    window,
)
from hailhq.core.knowledge.search import (
    holding_pieces,
    nearby_pieces,
    search_pieces,
)
from hailhq.core.knowledge.text import query_terms, terms
from hailhq.core.models import KnowledgeDocument, KnowledgePiece
from hailhq.core.prompts import (
    knowledge_codes_section,
    knowledge_no_match,
    knowledge_section,
)
from sqlalchemy import Text, case, cast, func, select

__all__ = [
    "CALL_MAX_SEARCHES",
    "CALL_PIECES",
    "CALL_TURNS",
    "REPLY_MAX_SEARCHES",
    "REPLY_PIECES",
    "TOOL_PIECES",
    "TURN_MAX_SEARCHES",
    "CallKnowledge",
    "ReplySearch",
    "fold_old_searches",
    "recent_user_text",
    "reply_knowledge",
    "with_knowledge",
    "worth_searching",
]

logger = logging.getLogger("hailhq.voicebot")

# Pieces added to a call's turn: few, since every token slows the reply
# (5 pieces are about 2,000 tokens).
CALL_PIECES = 5
# Pieces added to a text or email reply, which has more time.
REPLY_PIECES = 5
# Pieces one search_knowledge call returns, for all its variations.
TOOL_PIECES = 6
# Caller sentences searched together on each turn, newest last, said within
# ``CALL_TURN_SECONDS`` of the latest.
CALL_TURNS = 3
CALL_TURN_SECONDS = 60.0
# search_knowledge queries (one per variation) a call may run, and one
# caller turn. Far above what a hard question needs: they stop a model that
# loops, or a caller who keeps the agent searching. One query costs about
# one embedding; each tool round the model makes costs a reply.
CALL_MAX_SEARCHES = 60
TURN_MAX_SEARCHES = 16
# search_knowledge queries one text or email reply may run.
REPLY_MAX_SEARCHES = 16
# Pieces put first for a code said in full, or else the closest code when a
# code matched none: the best piece of each document that holds the code,
# ranked by the question (``MemoryIndex.holding``). A code named on a short
# form or table ranks far below the data sheets of other models by meaning
# alone; each document naming it is another source on that model.
CODE_PIECES = 3
# search_knowledge answers kept per call, by query.
_CACHED_ANSWERS = 64

# search_knowledge answers for the model (it tells the person in their
# language).
_NOT_READY = "The documents are still loading. Try again in a moment."
_LIMIT = (
    "No more searches are possible in this conversation. Answer from what "
    "you found, or offer to follow up."
)
_FAILED = "The search did not work. Try again, or say you are not sure."
SEARCH_TOOL = SEARCH_KNOWLEDGE.name
# What an old search result becomes in later model requests.
_FOLDED = "Earlier search results, left out. Search again if you need them."
# The load ended without anything to search (no pieces, or it failed): a
# retry would get the same answer.
_UNAVAILABLE = (
    "The documents cannot be searched in this call. Say you are not sure, "
    "or offer to follow up."
)


def _nothing_found(searched: list[str], skipped: list[str]) -> str:
    """No passage for ``searched``; ``skipped`` were past the search limit
    and never run, so the model must not read them as "not found"."""
    text = (
        "Nothing in the documents matches: "
        + "; ".join(searched)
        + ". Try other variations, or say you could not find it."
    )
    if skipped:
        text += " Not searched (search limit reached): " + "; ".join(skipped) + "."
    return text


def _strip_punctuation(word: str) -> str:
    """``word`` without leading or trailing punctuation, in any script
    (Unicode category P*)."""
    start, end = 0, len(word)
    while start < end and unicodedata.category(word[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(word[end - 1]).startswith("P"):
        end -= 1
    return word[start:end]


def _without(first: list[Hit], rest: list[Hit]) -> list[Hit]:
    """``rest`` without the pieces already in ``first``."""
    seen = {h.piece.id for h in first}
    return [h for h in rest if h.piece.id not in seen]


def _around_best(
    found: list[Hit], hits: list[Hit], limit: int
) -> tuple[list[Hit], int, list[Hit]]:
    """The hits to read after the code pieces ``found``, how many of them
    to keep, and the pieces to read with the text around them
    (``_read_windows``). The text around the best hit is always read. With
    code pieces, the text around the best of them that the question's own
    search also found is read too, first: a misheard code can rank another
    product's file first for the caller's words, and a data sheet's other
    figures sit in the pieces around the one that matched. Reading both
    keeps the best hit's text when a code was guessed on a turn about
    something else. A code piece the question did not find, or with no
    text around it (a spreadsheet row), adds no window."""
    rest = _without(found, hits)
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
    return rest, limit - len(found), centres


async def _read_windows(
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


# The most of a message used as the search question.
_QUERY_CHARS = 1000
# Longest a call turn waits for its question's vector before it searches
# by keywords alone. The request itself may run on (``QUERY_TIMEOUT``) and
# serve the same words again.
CALL_EMBED_WAIT = 1.0
# Question vectors kept per call, newest last.
_CACHED_VECTORS = 8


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
    is ("Price?", "价格？"). Otherwise a text or email needs two search
    words, and a call turn two non-filler words or three spoken words."""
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
        return len(words) + dropped >= 2
    spoken = [w for w in text.split() if any(c.isalnum() for c in w)]
    return len(meaning) + dropped >= 2 or len(spoken) >= 3


def fold_old_searches(chat_ctx: Any) -> Any:
    """``chat_ctx``, or a copy where each search_knowledge result from
    before the caller's latest message is replaced by ``_FOLDED``: old
    passages would ride along in every later model request, adding cost and
    reply time for the rest of the call. Results of the current turn stay
    whole (the model is still using them)."""
    items = list(getattr(chat_ctx, "items", []))
    latest = max(
        (
            i
            for i, item in enumerate(items)
            if getattr(item, "type", None) == "message" and item.role == "user"
        ),
        default=-1,
    )
    if latest < 0:
        # No caller message yet (the agent leads, as on an outbound call):
        # every result belongs to the current turn. ``items[:-1]`` would
        # fold all but the last one.
        return chat_ctx
    old = [
        i
        for i, item in enumerate(items[:latest])
        if getattr(item, "type", None) == "function_call_output"
        and item.name == SEARCH_TOOL
        and item.output != _FOLDED
    ]
    if not old:
        return chat_ctx
    folded = chat_ctx.copy()
    for i in old:
        folded.items[i] = items[i].model_copy(update={"output": _FOLDED})
    return folded


def recent_user_text(
    chat_ctx: Any, turns: int = CALL_TURNS, seconds: float = CALL_TURN_SECONDS
) -> str:
    """The caller's last ``turns`` messages in ``chat_ctx``, oldest first,
    one per line: those said within ``seconds`` of the latest. Speech
    recognition cuts a code said with a pause in two ("NGT", then "400, l
    v"); searched alone, neither part finds it. Empty when the latest item
    from the caller has no text (the agent leads the turn). At most
    ``_QUERY_CHARS`` characters, the latest kept whole."""
    said: list[tuple[float, str]] = []
    for item in reversed(list(getattr(chat_ctx, "items", []))):
        if getattr(item, "type", None) != "message" or item.role != "user":
            continue
        text = (item.text_content or "").strip()
        if not said and not text:
            return ""
        at = float(getattr(item, "created_at", 0.0) or 0.0)
        # Measured from the latest sentence, not the oldest kept so far.
        if said and said[-1][0] - at > seconds:
            break
        if text:
            said.insert(0, (at, text)) if said else said.append((at, text))
        if len(said) >= turns:
            break
    lines = [t for _, t in said]
    while len(lines) > 1 and len("\n".join(lines)) > _QUERY_CHARS:
        lines.pop(0)
    return "\n".join(lines)[-_QUERY_CHARS:]


def pieces_section(
    hits: list[Hit], codes: list[str] | None = None, *, can_search: bool = False
) -> str | None:
    """The passages and the closest codes, or None when there are neither."""
    parts = [
        knowledge_section(
            [
                (h.piece.document_name, h.piece.page, h.piece.csv_row, h.piece.text)
                for h in hits
            ],
            can_search=can_search,
        ),
        knowledge_codes_section(codes or []),
    ]
    return "\n\n".join(p for p in parts if p) or None


def _merge(lists: list[list[Hit]], limit: int) -> list[Hit]:
    """Several searches' hits in one list, fused by rank (``index.fuse``)."""
    by_id = {h.piece.id: h for hits in lists for h in hits}
    ranked = [[h.piece.id for h in hits] for hits in lists]
    return [Hit(by_id[pid].piece, score) for pid, score in fuse(ranked, limit)]


def _query_key(query: str) -> str:
    return " ".join(query.casefold().split())


def _fresh_queries(queries: list[str], answered: dict[str, Any]) -> dict[str, str]:
    """The queries not answered yet, by key (``_query_key``), each as the
    model first wrote it, in order."""
    fresh: dict[str, str] = {}
    for query in queries:
        key = _query_key(query)
        if key not in answered and key not in fresh:
            fresh[key] = query
    return fresh


class _Vector(enum.Enum):
    """A text not embedded yet: ``_closest`` embeds it when a code needs
    it. A None vector is a request that failed or timed out, not sent
    again."""

    LATER = "later"


def _joined_vector(vectors: list[np.ndarray | None]) -> np.ndarray | None:
    """One vector for several queries searched together: their mean, as a
    unit vector (its cosine ranks like the mean of the queries' cosines).
    The code step ranks by it instead of asking for the joined text's own
    vector (one more request, and on a call up to ``CALL_EMBED_WAIT`` of
    silence). None when no query has one: words alone."""
    have = [np.asarray(v, dtype=np.float32) for v in vectors if v is not None]
    if not have:
        return None
    mean = np.mean(have, axis=0)
    norm = float(np.linalg.norm(mean))
    return mean / norm if norm else None


def _code_for(book: CodeBook, text: str) -> tuple[list[str], list[str]]:
    """The closest codes to offer for ``text``, and the codes whose pieces
    go first: the ones ``text`` names in full, the one named last first
    (``CodeBook.named``), then the closest one, at most ``CODE_PIECES``."""
    codes = book.closest(text)
    # The closest code too, when one was misheard: the model offers it, and
    # its pieces answer when the caller says yes.
    holds = list(dict.fromkeys([*book.named(text), *codes[:1]]))
    return codes, holds[:CODE_PIECES]


def _take_turns(lists: list[list[Hit]], limit: int) -> list[Hit]:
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


def _naming(hits: list[Hit], code: str) -> list[Hit]:
    """The keyword ``hits`` for ``code``'s words that name the code, one
    place per document, at most ``CODE_PIECES``. Other models that share
    most of its words are left out: they would go first as its pieces."""
    return one_per_document(
        [h for h in hits if holds_code(h.piece.text, code)], CODE_PIECES
    )


class CallKnowledge:
    """One call's knowledge base. ``start`` it once; ``context_for`` is
    safe to call at any time and never raises."""

    def __init__(self, organization_id: UUID, agent_id: UUID) -> None:
        self.organization_id = organization_id
        self.agent_id = agent_id
        self._task: asyncio.Task | None = None
        self._embedder: Embedder | None = None
        self._index: MemoryIndex | None = None
        self._in_sql = False
        # True once the database says the agent and workspace use the
        # knowledge base: from then on every turn gets passages or the
        # no-match rule.
        self._uses = False
        # Set once the access check ran (whatever it said, or failed).
        self._checked = asyncio.Event()
        self._codes: CodeBook | None = None
        # The last turn searched: its text, whether the rules named the
        # search tool, and the block.
        self._last: tuple[str, bool, str | None] | None = None
        # The last searched turn offered the closest codes: the caller's
        # next answer ("yes") confirms one, and is searched with the
        # sentences before it.
        self._offered_codes = False
        self._vectors: dict[str, asyncio.Task] = {}
        # search_knowledge: queries run in the call and in the current turn
        # (the caller text it answers), and each query's hits by its key.
        # True once ``searcher`` gave the call its tool: the rules then say
        # when to use it.
        self._tool = False
        self._searches = 0
        self._turn = ""
        self._turn_key = ""
        self._turn_searches = 0
        self._answers: dict[str, list[Hit]] = {}
        # Each answered query's vector, kept with its answer: a repeated
        # query still ranks the code step (``_joined_vector``).
        self._asked: dict[str, np.ndarray | None] = {}
        # One search at a time: two tool calls in one model response would
        # otherwise both run (and count) a query neither has answered yet.
        self._lock = asyncio.Lock()

    def start(self) -> None:
        self._task = asyncio.create_task(self._load(), name="knowledge-load")

    @property
    def ready(self) -> bool:
        return (
            self._task is not None
            and self._task.done()
            and (self._index is not None or self._in_sql)
        )

    async def _load(self) -> None:
        try:
            async with session_scope() as db:
                uses = await agent_uses_knowledge(
                    db, self.organization_id, self.agent_id
                )
                self._uses = uses
                self._checked.set()
                if not uses:
                    return
                embedder = get_embedder()
                model = embedder.model if embedder is not None else None
                count = (
                    await db.execute(
                        select(func.count())
                        .select_from(KnowledgePiece)
                        .where(KnowledgePiece.organization_id == self.organization_id)
                    )
                ).scalar_one()
                if not count:
                    return
                rows = []
                if count <= MEMORY_MAX_PIECES:
                    rows = (
                        await db.execute(
                            select(
                                KnowledgePiece.id,
                                KnowledgePiece.document_id,
                                KnowledgeDocument.name,
                                KnowledgePiece.text,
                                KnowledgePiece.page,
                                KnowledgePiece.csv_row,
                                KnowledgePiece.ordinal,
                                # Text: parsed in a thread, not on the loop.
                                # Only vectors of the configured model.
                                case(
                                    (
                                        KnowledgePiece.embedding_model == model,
                                        cast(KnowledgePiece.embedding, Text),
                                    ),
                                    else_=None,
                                ).label("embedding"),
                            )
                            .join(
                                KnowledgeDocument,
                                KnowledgeDocument.id == KnowledgePiece.document_id,
                            )
                            .where(
                                KnowledgePiece.organization_id == self.organization_id,
                                KnowledgeDocument.organization_id
                                == self.organization_id,
                            )
                        )
                    ).all()
                codes = await _code_book(db, self.organization_id)
            # No embedding API: the call keeps keyword search, like texts
            # and email.
            self._codes = codes
            if rows:
                self._index = await asyncio.to_thread(_build_index, rows)
            else:
                self._in_sql = True
            self._embedder = embedder
            logger.info(
                "knowledge base loaded: %d pieces%s",
                count,
                " (SQL)" if self._in_sql else "",
            )
        except Exception as exc:
            self._index, self._in_sql = None, False
            logger.warning(
                "knowledge base not loaded (%s); the call goes on without passages",
                type(exc).__name__,
            )
        finally:
            self._checked.set()

    async def searcher(self) -> Callable[[list[str]], Awaitable[str]] | None:
        """The search_knowledge tool's search, once the access check says
        the agent and workspace use the knowledge base; None when they do
        not. Waits for the check however long it takes (the load always
        ends it): the call does not wait, as the tool joins it later
        (``_add_search_tool``). The rules name the tool only after
        ``search_on``."""
        await self._checked.wait()
        return self.search if self._uses else None

    def search_on(self) -> None:
        """The agent has the search_knowledge tool now: the rules tell the
        model when to call it."""
        self._tool = True

    async def context_for(self, text: str) -> str | None:
        """The reference block for the caller's ``text``. When the agent
        uses the knowledge base but no passage answers (not loaded yet,
        nothing worth searching, nothing found, or an error): the no-match
        rule. None when there is no caller text (a turn the agent leads,
        such as the greeting), or the agent does not use the knowledge base
        (or that is not known yet)."""
        if not text:
            return None
        self._turn = text
        section = await self._passages_for(text)
        if section is None and self._uses:
            # No search on a filler turn ("okay, thanks"): it would only add
            # a model round. The written lookup rule stays: a "yes please"
            # to an offer to write is a filler turn too.
            latest = text.rsplit("\n", 1)[-1]
            return knowledge_no_match(
                can_search=self._can_search and worth_searching(latest, call=True),
                has_tool=self._can_search,
            )
        return section

    @property
    def _can_search(self) -> bool:
        """The tool exists and can answer: still loading, or loaded. A load
        that ended with nothing to search would only waste a model round."""
        if not self._tool:
            return False
        return self.ready or self._task is None or not self._task.done()

    async def _passages_for(self, text: str) -> str | None:
        # The latest sentence decides ("yes, thanks" after a question is
        # filler); the sentences before it only help find what it means. A
        # filler answer to "Do you mean ...?" (the closest codes) is
        # searched: the sentences before it hold the code it confirms.
        latest = text.rsplit("\n", 1)[-1]
        if not self.ready or not text:
            return None
        if not worth_searching(latest, call=True) and not self._offered_codes:
            return None
        can_search = self._can_search
        if self._last is not None and self._last[:2] == (text, can_search):
            # The same turn again (a tool round, or the preemptive reply
            # and the real one): no second search. A block from before the
            # tool came (``search_on``) is built again with its rule.
            return self._last[2]
        vector = await self._vector_for(text)
        try:
            hits = await self._search(text, vector, CALL_PIECES)
            codes, hits = await self._arrange(text, hits, CALL_PIECES, vector)
            section = pieces_section(hits, codes, can_search=can_search)
        except Exception as exc:
            logger.warning("knowledge search failed (%s)", type(exc).__name__)
            return None
        self._offered_codes = bool(codes)
        if vector is not None or self._embedder is None:
            # A keyword-only answer is not kept: the same words again may
            # have their vector by then.
            self._last = (text, can_search, section)
        return section

    async def _search(
        self, text: str, vector: np.ndarray | None, limit: int
    ) -> list[Hit]:
        if self._index is not None:
            return await asyncio.to_thread(self._index.search, text, vector, limit)
        async with session_scope() as db:
            return await search_pieces(
                db,
                self.organization_id,
                text,
                vector,
                limit,
                model=self._embedder.model if self._embedder else None,
            )

    async def _with_window(
        self, hits: list[Hit], limit: int, centres: list[Hit]
    ) -> list[Hit]:
        """``_read_windows`` on this call's index, or else in SQL."""

        async def nearby(piece: Piece) -> Sequence[Piece]:
            if self._index is not None:
                return self._index.nearby(piece)
            async with session_scope() as db:
                return await nearby_pieces(db, self.organization_id, piece)

        return await _read_windows(hits, limit, centres, nearby)

    async def _arrange(
        self,
        text: str,
        hits: list[Hit],
        limit: int,
        vector: np.ndarray | None | _Vector = _Vector.LATER,
    ) -> tuple[list[str], list[Hit]]:
        """The closest codes to ``text`` and the pieces for the model: the
        closest code's pieces first, then ``hits``, with the text around the
        best code piece and around the best hit read, in the places left
        (see ``_with_window``: nothing cuts the window afterwards)."""
        codes, found = await self._closest(text, vector)
        rest = await self._with_window(*_around_best(found, hits, limit))
        # A code piece can sit next to the best hit: it is read once.
        return codes, [*found, *_without(found, rest)]

    async def _closest(
        self, text: str, vector: np.ndarray | None | _Vector = _Vector.LATER
    ) -> tuple[list[str], list[Hit]]:
        """The closest codes to ``text`` (see ``knowledge.codes``) and the
        pieces of the codes it names, or else of the closest one
        (``_code_for``): ranked by ``text`` among the pieces that hold each
        code, ``CODE_PIECES`` in all (``_take_turns``). ``vector`` is
        ``text``'s. Fails open: on an error, none (logged)."""
        if not self._codes:
            return [], []
        try:
            codes, holds = await asyncio.to_thread(_code_for, self._codes, text)
        except Exception as exc:
            logger.warning("knowledge: closest codes failed (%s)", type(exc).__name__)
            return [], []
        if not holds:
            return codes, []
        try:
            if vector is _Vector.LATER:
                vector = await self._vector_for(text)
            # Each code on its own session, at once: a turn naming several
            # codes waits for the slowest, not their sum.
            lists = await asyncio.gather(
                *(self._holding(code, text, vector) for code in holds)
            )
            found = _take_turns(lists, CODE_PIECES)
        except Exception as exc:
            # The suggestions stay: the model can still ask about them.
            logger.warning("knowledge: code pieces failed (%s)", type(exc).__name__)
            return codes, []
        return codes, found

    async def _holding(
        self, code: str, text: str, vector: np.ndarray | None
    ) -> list[Hit]:
        """The pieces of ``code`` for ``_closest``: ranked by ``text`` among
        the pieces that hold it, at most ``CODE_PIECES``."""
        if self._index is not None:
            found = await asyncio.to_thread(
                self._index.holding, code, text, vector, CODE_PIECES
            )
        else:
            async with session_scope() as db:
                found = await holding_pieces(
                    db,
                    self.organization_id,
                    code,
                    text,
                    vector,
                    CODE_PIECES,
                    model=self._embedder.model if self._embedder else None,
                )
        if found is None:
            # No piece holds the code as one search word (a very long
            # code): its words alone (``_naming``).
            found = _naming(await self._search(code, None, CANDIDATES), code)
        return found

    async def search(self, queries: list[str]) -> str:
        """search_knowledge on a call: each query searched like a turn
        (``TOOL_PIECES`` in all), with the closest codes. A query already
        run in this call is answered from memory and not counted. Refused
        past ``TURN_MAX_SEARCHES`` in the current caller turn or
        ``CALL_MAX_SEARCHES`` in the call. Never raises."""
        async with self._lock:
            return await self._search_queries(queries)

    async def _search_queries(self, queries: list[str]) -> str:
        if not self.ready:
            loading = self._task is None or not self._task.done()
            return Refusal(_NOT_READY if loading else _UNAVAILABLE)
        if self._turn != self._turn_key:
            self._turn_key, self._turn_searches = self._turn, 0
        # Each new query by its key, searched as the model wrote it (case
        # and all): the embedding sees the original text.
        fresh = _fresh_queries(queries, self._answers)
        room = min(
            CALL_MAX_SEARCHES - self._searches,
            TURN_MAX_SEARCHES - self._turn_searches,
        )
        if fresh and room <= 0:
            logger.warning("knowledge: search limit reached")
            return Refusal(_LIMIT)
        run = list(fresh)[: max(room, 0)]
        past = set(list(fresh)[len(run) :])
        skipped = [fresh[k] for k in fresh if k in past]
        self._searches += len(run)
        self._turn_searches += len(run)
        done = 0
        try:
            vectors = await asyncio.gather(*(self._vector_for(fresh[k]) for k in run))
            for key, vector in zip(run, vectors):
                self._answers[key] = await self._search(fresh[key], vector, TOOL_PIECES)
                self._asked[key] = vector
                done += 1
            lists = [
                self._answers[_query_key(q)]
                for q in queries
                if _query_key(q) in self._answers
            ]
            # After reading this call's answers: a cached one it reuses may
            # be the oldest.
            joined = _joined_vector([self._asked.get(_query_key(q)) for q in queries])
            while len(self._answers) > _CACHED_ANSWERS:
                oldest = next(iter(self._answers))
                self._answers.pop(oldest)
                self._asked.pop(oldest, None)
            hits = _merge(lists, TOOL_PIECES)
            codes, hits = await self._arrange(
                "\n".join(queries), hits, TOOL_PIECES, joined
            )
        except Exception as exc:
            # A failed search does not use up the budget: the retry may run.
            # Queries already answered stay counted (the retry reads them
            # from memory, or they were dropped from it after they ran).
            unused = len(run) - done
            self._searches -= unused
            self._turn_searches -= unused
            logger.warning("knowledge tool search failed (%s)", type(exc).__name__)
            return Refusal(_FAILED)
        searched = [q for q in queries if _query_key(q) not in past]
        return pieces_section(hits, codes) or _nothing_found(searched, skipped)

    async def _vector_for(self, text: str) -> np.ndarray | None:
        """The question's vector, or None (keyword search) on an error or
        after ``CALL_EMBED_WAIT``. One request per distinct text: an early
        (preemptive) turn and the confirmed one with the same words share
        it, and cancelling the early turn leaves it running."""
        if self._embedder is None:
            return None
        task = self._vectors.get(text)
        if (
            task is not None
            and task.done()
            and (task.cancelled() or task.exception() is not None)
        ):
            task = None  # Failed before: ask again.
        if task is None:
            task = asyncio.create_task(
                self._embedder.embed_query(text, timeout=QUERY_TIMEOUT),
                name="knowledge-embed",
            )
            task.add_done_callback(_consume)
            self._vectors[text] = task
            while len(self._vectors) > _CACHED_VECTORS:
                self._vectors.pop(next(iter(self._vectors)))
        try:
            return await asyncio.wait_for(asyncio.shield(task), CALL_EMBED_WAIT)
        except asyncio.TimeoutError:
            logger.warning(
                "knowledge: no question vector within %.1f s; keyword search",
                CALL_EMBED_WAIT,
            )
        except EmbeddingUnavailable as exc:
            logger.warning("knowledge: embedding API failed (%s); keyword search", exc)
        except Exception as exc:
            logger.warning(
                "knowledge: question vector failed (%s); keyword search",
                type(exc).__name__,
            )
        return None


async def _code_book(db: Any, organization_id: UUID) -> CodeBook | None:
    """The workspace's serial IDs, or None (logged): the closest codes are
    extra, so their failure never stops the passages."""
    try:
        return await load_code_book(db, organization_id)
    except Exception as exc:
        logger.warning("knowledge: serial IDs not loaded (%s)", type(exc).__name__)
        return None


def _consume(task: asyncio.Task) -> None:
    """Read a finished embedding task's error, so a request nobody awaits
    any more never logs "exception was never retrieved"."""
    if not task.cancelled():
        task.exception()


def _build_index(rows) -> MemoryIndex:
    pieces = [
        Piece(
            id=r.id,
            document_id=r.document_id,
            document_name=r.name,
            text=r.text,
            page=r.page,
            csv_row=r.csv_row,
            ordinal=r.ordinal,
        )
        for r in rows
    ]
    # A zero row for a piece with no vector of the configured model (the
    # query left it out): found by keywords only.
    vectors = np.zeros((len(rows), DIMS), dtype=np.float32)
    for i, r in enumerate(rows):
        if r.embedding:
            vectors[i] = np.asarray(r.embedding.strip("[]").split(","), np.float32)
    return MemoryIndex(pieces, vectors)


class ReplySearch:
    """search_knowledge for one text or email reply: SQL hybrid search for
    each query, the closest codes, at most ``REPLY_MAX_SEARCHES`` queries.
    Never raises."""

    def __init__(self, organization_id: UUID) -> None:
        self.organization_id = organization_id
        self._searches = 0
        self._answers: dict[str, list[Hit]] = {}
        # As on calls (``CallKnowledge._asked``).
        self._asked: dict[str, np.ndarray | None] = {}
        self._codes: CodeBook | None = None
        # One search at a time, as on calls (``CallKnowledge._lock``).
        self._lock = asyncio.Lock()

    async def __call__(self, queries: list[str]) -> str:
        async with self._lock:
            return await self._search_queries(queries)

    async def _search_queries(self, queries: list[str]) -> str:
        fresh = _fresh_queries(queries, self._answers)
        room = REPLY_MAX_SEARCHES - self._searches
        if fresh and room <= 0:
            return Refusal(_LIMIT)
        run = list(fresh)[: max(room, 0)]
        past = set(list(fresh)[len(run) :])
        skipped = [fresh[k] for k in fresh if k in past]
        self._searches += len(run)
        try:
            embedder = get_embedder()
            vectors = await asyncio.gather(
                *(_reply_vector(embedder, fresh[key]) for key in run)
            )
            for key, vector in zip(run, vectors):
                async with session_scope() as db:
                    self._answers[key] = await search_pieces(
                        db,
                        self.organization_id,
                        fresh[key],
                        vector,
                        TOOL_PIECES,
                        model=embedder.model if embedder else None,
                    )
                self._asked[key] = vector
            hits = _merge(
                [
                    self._answers[_query_key(q)]
                    for q in queries
                    if _query_key(q) in self._answers
                ],
                TOOL_PIECES,
            )
            codes, hits = await _reply_arrange(
                self,
                self.organization_id,
                "\n".join(queries),
                hits,
                TOOL_PIECES,
                _joined_vector([self._asked.get(_query_key(q)) for q in queries]),
            )
        except Exception as exc:
            # As on calls: a failed query does not use up the budget.
            self._searches -= sum(1 for q in run if q not in self._answers)
            logger.warning("knowledge tool search failed (%s)", type(exc).__name__)
            return Refusal(_FAILED)
        searched = [q for q in queries if _query_key(q) not in past]
        return pieces_section(hits, codes) or _nothing_found(searched, skipped)

    async def closest(
        self, text: str, vector: np.ndarray | None | _Vector = _Vector.LATER
    ) -> tuple[list[str], list[Hit]]:
        """As ``CallKnowledge._closest``, in SQL: the workspace's codes are
        read once per reply. Fails open: on an error, none (logged)."""
        try:
            async with session_scope() as db:
                if self._codes is None:
                    self._codes = await load_code_book(db, self.organization_id)
            if not self._codes:
                return [], []
            codes, holds = await asyncio.to_thread(_code_for, self._codes, text)
        except Exception as exc:
            logger.warning("knowledge: closest codes failed (%s)", type(exc).__name__)
            return [], []
        if not holds:
            return codes, []
        try:
            embedder = get_embedder()
            if vector is _Vector.LATER:
                vector = await _reply_vector(embedder, text)
            model = embedder.model if embedder else None
            # As on calls: each code on its own session, at once.
            lists = await asyncio.gather(
                *(
                    _reply_holding(self.organization_id, code, text, vector, model)
                    for code in holds
                )
            )
            found = _take_turns(lists, CODE_PIECES)
        except Exception as exc:
            # As on calls: the suggestions stay.
            logger.warning("knowledge: code pieces failed (%s)", type(exc).__name__)
            return codes, []
        return codes, found


async def _reply_holding(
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
            found = _naming(
                await search_pieces(db, organization_id, code, None, CANDIDATES),
                code,
            )
    return found


async def _reply_arrange(
    search: ReplySearch | None,
    organization_id: UUID,
    text: str,
    hits: list[Hit],
    limit: int,
    vector: np.ndarray | None | _Vector = _Vector.LATER,
) -> tuple[list[str], list[Hit]]:
    """As ``CallKnowledge._arrange``, in SQL. The closest codes come from
    ``search`` (the reply has the search_knowledge tool). ``vector`` is
    ``text``'s, when already asked for."""
    codes, found = await search.closest(text, vector) if search else ([], [])
    rest = await _reply_window(organization_id, *_around_best(found, hits, limit))
    # A code piece can sit next to the best hit: it is read once.
    return codes, [*found, *_without(found, rest)]


async def _reply_window(
    organization_id: UUID, hits: list[Hit], limit: int, centres: list[Hit]
) -> list[Hit]:
    """As ``CallKnowledge._with_window``, in SQL."""

    async def nearby(piece: Piece) -> Sequence[Piece]:
        async with session_scope() as db:
            return await nearby_pieces(db, organization_id, piece)

    return await _read_windows(hits, limit, centres, nearby)


async def _reply_vector(embedder: Embedder | None, query: str) -> np.ndarray | None:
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


async def reply_knowledge(
    organization_id: UUID,
    agent_id: UUID,
    message: str,
    *,
    agent_knowledge: bool | None = None,
    search: ReplySearch | None = None,
) -> str | None:
    """The reference block for a text or email reply to ``message``: SQL
    hybrid search. Keyword search alone when the embedding API fails
    (logged). When the agent uses the knowledge base but no passage answers
    (nothing worth searching, nothing found, or a failed search, logged):
    the no-match rule. None when the agent or workspace does not use the
    knowledge base (``agent_knowledge`` False: no query at all), or the
    access check fails (logged; fails open like the rest of the knowledge
    base, so a database error never stops a reply). With ``search`` (the
    reply has the search_knowledge tool), the rules say when to use it, and
    the closest codes come from it."""
    if agent_knowledge is False:
        return None
    query = message.strip()[:_QUERY_CHARS]
    try:
        async with session_scope() as db:
            if not await agent_uses_knowledge(db, organization_id, agent_id):
                return None
    except Exception as exc:
        logger.warning("knowledge access check failed (%s)", type(exc).__name__)
        return None
    can_search = search is not None
    no_match = knowledge_no_match(can_search=can_search)
    if not worth_searching(query):
        return knowledge_no_match(has_tool=can_search)
    try:
        embedder = get_embedder()
        vector = await _reply_vector(embedder, query)
        async with session_scope() as db:
            hits = await search_pieces(
                db,
                organization_id,
                query,
                vector,
                REPLY_PIECES,
                model=embedder.model if embedder else None,
            )
        codes, hits = await _reply_arrange(
            search, organization_id, query, hits, REPLY_PIECES, vector
        )
        return pieces_section(hits, codes, can_search=can_search) or no_match
    except Exception as exc:
        logger.warning("knowledge search for a reply failed (%s)", type(exc).__name__)
        return no_match


def with_knowledge(messages: list[dict[str, Any]], section: str | None) -> list[dict]:
    """``messages`` with the reference block as a second system message,
    right after the instructions (every provider takes it there)."""
    if not section:
        return messages
    return [messages[0], {"role": "system", "content": section}, *messages[1:]]
