"""The knowledge base's re-ranker: Cohere's Rerank API reads the question
and each passage a search found together, and orders the passages by how
well each answers it. The hybrid search (``index``, ``search``) only merges
two ranked lists (meaning and words); a cross-encoder reads the texts, so
it puts the passage that answers above one that shares the question's
words (another model's warranty, a data sheet that names the same series).

Each search asks for ``POOL`` hits and keeps the best ``limit`` after the
re-ranker. The code step (``passages.arrange``) runs after it, unchanged:
the pieces of a code the question names still come first.

Settings (``hailhq.core.config``):

* ``cohere_api_key`` (``COHERE_API_KEY``): empty, no re-ranking.
* ``hail_rerank_model``: code default ``rerank-v5.0-fast``.

Fails open: no key, an error or the timeout keeps the search's own order,
with one warning. Calls wait ``CALL_TIMEOUT`` at most (the caller hears
silence meanwhile); texts, email and the search API ``TIMEOUT``. Nothing
here logs text or the key.
"""

from __future__ import annotations

import asyncio
import logging
import weakref

import httpx
from hailhq.core.config import settings
from hailhq.core.knowledge.index import Hit

__all__ = ["CALL_TIMEOUT", "POOL", "TIMEOUT", "reranked", "warm"]

logger = logging.getLogger(__name__)

# The hits a search reads for the re-ranker: the right passage is usually
# in the hybrid search's first 30 when it is not in its first 5.
POOL = 30
# Seconds a call waits for the order; a text, an email or the search API.
CALL_TIMEOUT = 0.6
TIMEOUT = 3.0
# Characters of one passage sent: pieces are about 500 tokens and CSV cards
# at most 2,000 characters, so this only guards the request size.
MAX_DOCUMENT_CHARS = 4000

_URL = "https://api.cohere.com/v2/rerank"
# A free request that opens the connection (TCP and TLS) before a call's
# first search, so that search fits in ``CALL_TIMEOUT``.
_CHECK_URL = "https://api.cohere.com/v1/check-api-key"
WARM_TIMEOUT = 5.0

_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    weakref.WeakKeyDictionary()
)
# A warm-up started after a failed order, one per event loop (kept so it is
# not collected): see ``_rewarm``.
_rewarming: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task] = (
    weakref.WeakKeyDictionary()
)


def _client() -> httpx.AsyncClient:
    """One client per event loop, on HTTP/2: a call's turns, and the
    several searches of one turn sent at once, share the connection
    ``warm`` opened, so none pays a TLS handshake inside ``CALL_TIMEOUT``."""
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            http2=True,
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=300),
        )
        _clients[loop] = client
    return client


async def warm() -> None:
    """Opens this event loop's connection to the re-ranker, when one is set
    up: a call runs it while its knowledge base loads, so its first turn
    does not pay the handshake inside ``CALL_TIMEOUT`` (a timeout drops the
    half-open connection, and every turn would start cold again). Never
    raises."""
    key = settings.cohere_api_key
    if not key:
        return
    try:
        async with asyncio.timeout(WARM_TIMEOUT):
            await _client().post(_CHECK_URL, headers={"Authorization": f"Bearer {key}"})
    except Exception as exc:
        logger.warning("knowledge: re-ranker warm-up failed (%s)", type(exc).__name__)


def _rewarm() -> None:
    """Opens a new connection in the background after an order failed on
    the way (a timeout or a network error): a timeout drops the
    connection, and a call's next turn would otherwise pay the handshake
    inside ``CALL_TIMEOUT``, time out and drop it again, every turn."""
    loop = asyncio.get_running_loop()
    task = _rewarming.get(loop)
    if task is None or task.done():
        _rewarming[loop] = loop.create_task(warm(), name="knowledge-rerank-rewarm")


def _document(hit: Hit) -> str:
    # The file name first: it often says what the passage is about (a
    # model, a series) when the passage itself does not.
    return f"{hit.piece.document_name}\n{hit.piece.text}"[:MAX_DOCUMENT_CHARS]


async def reranked(
    query: str, hits: list[Hit], limit: int, *, timeout: float = TIMEOUT
) -> list[Hit]:
    """The best ``limit`` of ``hits`` for ``query``, by the re-ranker; the
    first ``limit`` in the search's order when it is not set up, fails or
    takes longer than ``timeout``. Never raises."""
    key = settings.cohere_api_key
    if not key or len(hits) <= 1:
        return hits[:limit]
    body = {
        "model": settings.hail_rerank_model,
        "query": " ".join(query.split()),
        "documents": [_document(h) for h in hits],
        "top_n": limit,
    }
    try:
        async with asyncio.timeout(timeout):
            response = await _client().post(
                _URL, json=body, headers={"Authorization": f"Bearer {key}"}
            )
        response.raise_for_status()
        order = [int(r["index"]) for r in response.json()["results"]]
        ranked = [hits[i] for i in dict.fromkeys(order) if 0 <= i < len(hits)]
    except Exception as exc:
        reason = (
            f"HTTP {exc.response.status_code}"
            if isinstance(exc, httpx.HTTPStatusError)
            else type(exc).__name__
        )
        logger.warning("knowledge: re-ranker failed (%s); search order", reason)
        if not isinstance(exc, httpx.HTTPStatusError):
            _rewarm()
        return hits[:limit]
    return ranked[:limit] or hits[:limit]
