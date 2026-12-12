"""The knowledge base's embeddings: one hosted embedding API, the same for
ingest (document pieces) and search (questions).

Two kinds of API, both settings (code defaults, ``hailhq.core.config``):

* ``hail_embedding_base_url`` empty (the default): the model on Vertex AI
  (``:predict``), signed by Hail's Google Cloud service account
  (``hailhq.core.google_cloud``). No Google Cloud project: keyword search
  alone, with one warning per process.
* ``hail_embedding_base_url`` set: any service that takes the OpenAI request
  ``{"model", "input", "dimensions"}`` at ``<base>/embeddings`` and answers
  ``{"data": [{"index", "embedding"}]}`` (OpenAI, OpenRouter), with
  ``hail_embedding_api_key`` as the Bearer token.
* ``hail_embedding_model``: default ``gemini-embedding-001``.
* ``hail_embedding_dimensions``: default 1536. ``knowledge_pieces.embedding``
  is ``halfvec(1536)``, so another width needs a migration and a re-embed;
  until then embeddings are off (logged).

Every vector is L2-normalized here, whatever the provider: Gemini returns
unnormalized vectors below 3072 dimensions, and the searches take a dot
product as the cosine. Each piece stores the model that embedded it
(``knowledge_pieces.embedding_model``); searches compare only vectors of
the current model, and the ingest worker re-embeds the rest
(``ingest.KnowledgeIngestWorker``).

Fails open: any error or timeout raises ``EmbeddingUnavailable``, which
every caller turns into keyword search (a call, a text, an email reply,
the search API) or a later retry (ingest).
Nothing here logs text or the key.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
import numpy as np
from hailhq.core import google_cloud
from hailhq.core.config import settings
from hailhq.core.urls import join_url

__all__ = [
    "BATCH",
    "DIMS",
    "MAX_INPUT_CHARS",
    "Embedder",
    "EmbeddingConfig",
    "EmbeddingUnavailable",
    "embedding_config",
    "get_embedder",
    "normalize",
]

logger = logging.getLogger(__name__)

# The width of ``knowledge_pieces.embedding`` (the knowledge base migration).
DIMS = 1536
# Texts per request: Vertex AI takes at most 250 for gemini-embedding-001
# (checked live on 2026-12-10: 250 answered, 251 refused), Gemini's
# OpenAI-compatible endpoint 100.
BATCH = 100
# Characters of one text sent: pieces are about 500 tokens and CSV cards at
# most 2,000 characters, so this only guards the model's input limit
# (2,048 tokens for gemini-embedding-001, which cuts longer input quietly).
MAX_INPUT_CHARS = 3000
# One question (a text, an email, the search API). Calls wait less
# (``hailhq.voicebot.knowledge``).
QUERY_TIMEOUT = 3.0
# One batch of document pieces.
BATCH_TIMEOUT = 30.0


# Answers that refuse the input itself (bad or too long); retrying the same
# texts never helps. 401, 403, 404 and 429 are the account or the setting.
_REFUSED = frozenset({400, 413, 422})


class EmbeddingUnavailable(RuntimeError):
    """The API failed, timed out or answered something unusable. The
    message names the cause (a status code or an exception type), never
    text. ``retry_after`` is the server's wait before a retry, in seconds:
    its Retry-After header, or the ``retryDelay`` Google puts in the body
    of a 429. ``status`` is the HTTP status, when there was one.
    ``refused``: the API refused these texts (a 400, 413 or 422, or a zero
    vector), so the same texts will fail again."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        refused: bool = False,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.refused = refused
        self.status = status


def _retry_after(response: httpx.Response) -> float | None:
    """The server's wait before a retry, in seconds: the Retry-After header
    (seconds), else a ``retryDelay`` such as "59s" in a Google error body
    (the OpenAI-compatible endpoint can send it there only)."""
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        pass
    try:
        details = response.json()
        if isinstance(details, list):
            details = details[0] if details else {}
        for item in details.get("error", {}).get("details", []) or []:
            delay = item.get("retryDelay") if isinstance(item, dict) else None
            if isinstance(delay, str) and delay.endswith("s"):
                return float(delay[:-1])
    except (ValueError, AttributeError, TypeError, IndexError):
        pass
    return None


@dataclass(frozen=True)
class EmbeddingConfig:
    # Empty: the model on Vertex AI, through Hail's Google Cloud project.
    base_url: str
    api_key: str
    model: str
    dims: int


def embedding_config() -> EmbeddingConfig | None:
    """The configured embedding API, or None when it cannot be used (no
    key, or a width the column cannot hold). The reason is logged once."""
    base_url = settings.hail_embedding_base_url
    api_key = settings.hail_embedding_api_key
    model, dims = settings.hail_embedding_model, settings.hail_embedding_dimensions
    if base_url:
        try:
            parts = urlsplit(base_url)
            parts.port  # noqa: B018 (raises ValueError on a bad port)
            host = parts.hostname if parts.scheme in ("http", "https") else None
        except ValueError:
            host = None
        if not host:
            _warn_once(
                "knowledge base: HAIL_EMBEDDING_BASE_URL is not an http(s) URL; "
                "search uses keywords only"
            )
            return None
        ready = bool(api_key)
    else:
        api_key = ""
        ready = google_cloud.configured()
    if not ready or not model:
        _warn_once(
            "knowledge base: no embedding API (GOOGLE_CLOUD_PROJECT, or "
            "HAIL_EMBEDDING_BASE_URL with HAIL_EMBEDDING_API_KEY); "
            "search uses keywords only"
        )
        return None
    if dims != DIMS:
        _warn_once(
            f"knowledge base: HAIL_EMBEDDING_DIMENSIONS is {dims} but "
            f"knowledge_pieces holds {DIMS}; a migration and a re-embed are "
            "needed first. Search uses keywords only"
        )
        return None
    return EmbeddingConfig(base_url, api_key, model, dims)


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def normalize(rows: np.ndarray) -> np.ndarray:
    """Each row scaled to length 1, as float32. A zero row is refused."""
    rows = np.asarray(rows, dtype=np.float32)
    norms = np.linalg.norm(rows, axis=-1, keepdims=True)
    if not np.all(np.isfinite(norms)) or np.any(norms == 0):
        raise EmbeddingUnavailable("a zero or invalid vector", refused=True)
    return rows / norms


# One HTTP client per event loop (a call process, the API, the text
# worker), so later requests reuse the TLS connection.
_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    weakref.WeakKeyDictionary()
)


def _client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=120)
        )
        _clients[loop] = client
    return client


class Embedder:
    """The configured embedding API. ``model`` is the id stored with each
    piece it embeds."""

    def __init__(self, config: EmbeddingConfig) -> None:
        self._config = config
        self._vertex = not config.base_url
        self._url = "" if self._vertex else join_url(config.base_url, "embeddings")
        self.model = config.model

    async def _prepare(self, texts: list[str]) -> tuple[str, dict, dict[str, str]]:
        """The URL, body and headers of one request."""
        inputs = [t[:MAX_INPUT_CHARS] for t in texts]
        if self._vertex:
            try:
                where = google_cloud.embedding_location()
            except ValueError as exc:
                # _request reports only the exception type: name the setting.
                _warn_once(f"knowledge base: {exc} Search uses keywords only")
                raise
            url = google_cloud.vertex_model_url(self._config.model, "predict", where)
            # No task type: the vectors then match the Gemini API's, so pieces
            # embedded there need no re-embed.
            body: dict = {
                "instances": [{"content": t} for t in inputs],
                "parameters": {"outputDimensionality": self._config.dims},
            }
            return url, body, await google_cloud.auth_headers(url)
        body = {
            "model": self._config.model,
            "input": inputs,
            "dimensions": self._config.dims,
        }
        return self._url, body, {"Authorization": f"Bearer {self._config.api_key}"}

    def _rows(self, answer: dict) -> list:
        """The vectors of an answer, in request order."""
        if self._vertex:
            return [p["embeddings"]["values"] for p in answer["predictions"]]
        # Gemini leaves out ``"index": 0`` (a protobuf default).
        data = sorted(answer["data"], key=lambda d: d.get("index", 0))
        return [d["embedding"] for d in data]

    async def _request(self, texts: list[str], timeout: float) -> np.ndarray:
        try:
            # One deadline for the Google token refresh and the request.
            async with asyncio.timeout(timeout):
                url, body, headers = await self._prepare(texts)
                response = await _client().post(
                    url, json=body, headers=headers, timeout=timeout
                )
        except Exception as exc:
            # Any failure, also a bad URL or key setting (httpx.InvalidURL,
            # UnicodeEncodeError) or missing Google Cloud credentials, never
            # only network errors.
            raise EmbeddingUnavailable(type(exc).__name__) from None
        if response.status_code != 200:
            raise EmbeddingUnavailable(
                f"HTTP {response.status_code}",
                retry_after=_retry_after(response),
                refused=response.status_code in _REFUSED,
                status=response.status_code,
            )
        try:
            rows = np.asarray(self._rows(response.json()), dtype=np.float32)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise EmbeddingUnavailable("an unreadable answer") from None
        if rows.shape != (len(texts), self._config.dims):
            raise EmbeddingUnavailable(f"vectors of shape {rows.shape}")
        return normalize(rows)

    async def embed(
        self, texts: list[str], *, timeout: float = BATCH_TIMEOUT
    ) -> np.ndarray:
        """Unit vectors for ``texts``, one row each, ``BATCH`` per request."""
        if not texts:
            return np.zeros((0, self._config.dims), dtype=np.float32)
        parts = [
            await self._request(texts[i : i + BATCH], timeout)
            for i in range(0, len(texts), BATCH)
        ]
        return np.concatenate(parts)

    async def embed_query(
        self, text: str, *, timeout: float = QUERY_TIMEOUT
    ) -> np.ndarray:
        """One question, as a unit vector."""
        return (await self._request([text], timeout))[0]


def get_embedder() -> Embedder | None:
    """The configured embedding API, or None (logged once) when there is no
    key or the width does not fit. Cheap: reads settings only."""
    config = embedding_config()
    return Embedder(config) if config is not None else None
