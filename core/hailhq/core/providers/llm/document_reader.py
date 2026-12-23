"""Reads one uploaded document with Anthropic's vision model and returns the
JSON the caller's schema asks for.

The models are tried in this order, each id once (``_models``):

1. ``DOCUMENT_READER_MODEL``, by default ``ANTHROPIC_BACKUP_MODEL`` (Haiku
   5.5: cheap and fast, and it reads images and PDFs).
2. ``ANTHROPIC_BACKUP_MODEL``.
3. ``ANTHROPIC_MODEL``.

Each model gets its own thinking-off value (``thinking_off`` in
``thinking.py``): Haiku 5.5 "disabled", Sonnet 5.5 "between_tools" (it
refuses "disabled" with a 400), Opus 5.5 none at all (it cannot turn
thinking off). Probed on 2026-11-16 on Bedrock eu-central-1:
``eu.anthropic.claude-haiku-5-5`` reads a PNG and a PDF with "disabled";
``eu.anthropic.claude-sonnet-5-5`` refuses "disabled" and reads both with
"between_tools".

Every model also needs image and PDF input and structured output (effort
"low", a JSON schema). The next model is tried only when another model can
help (``_next_model_may_help``): a 403 or 404 (a missing model or one
without access), a 429 (rate limits are set per model), a 5xx, a connection
error, or a 400 or 424 whose text holds one of the probed phrases in
``_MODEL_ERRORS`` (an unknown id, a base id that needs an inference profile,
a refused thinking value, a parameter not supported on this model). Never
after a timeout, and never after any other 400 or 424, or a 413: those are
about the file, and the document is not sent to more models. Only while ``_MIN_SEND_S`` is
left of the same deadline. One read is used for all the tries. A model that
cannot take the request is harmless: its try fails and the read fails open.
They run on Amazon Bedrock when ``ANTHROPIC_BEDROCK_REGION`` is set (then
Bedrock ids, like ``eu.anthropic.claude-haiku-5-5``), else on Anthropic's
API with ``ANTHROPIC_API_KEY``. With neither, or with no model id, nothing
is read. Every model is Anthropic's: the documents never go to another
provider.

``read_text`` sends text only (the knowledge base's automatic tags,
``hailhq.core.knowledge.tagger``, and the send intent check in
``hailhq.core.compliance_gate``) to ``ANTHROPIC_BACKUP_MODEL`` alone, with
the same client, thinking off, effort "low" and a JSON schema. Probed on
2026-12-04 on Bedrock eu-central-1 with ``eu.anthropic.claude-haiku-5-5``:
an invented guide of 415 input tokens gave its brand and serial IDs in
45 output tokens, in under 2 s.

The document goes to the model provider and nowhere else. Nothing here logs
the file, the prompt or the answer: only the exception type on a failure,
and which try it was.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import weakref
from collections.abc import Callable
from typing import Any

import anthropic
from hailhq.core.config import settings
from hailhq.core.isolated_process import run_isolated
from hailhq.core.providers.llm.bedrock import bedrock_client
from hailhq.core.providers.llm.thinking import thinking_off

__all__ = [
    "READABLE_TYPES",
    "document_reader_configured",
    "read_document",
    "read_text",
    "text_reader_configured",
]

logger = logging.getLogger(__name__)

# The file types the model reads. A PDF is read page by page (images and text).
READABLE_TYPES = {"image/jpeg", "image/png", "application/pdf"}

# Enough for one form's worth of values. Short on purpose: the answer is JSON.
_MAX_TOKENS = 2048
# Every file is prepared in a child process without credentials, under CPU
# and memory limits (document_image.py, run by core/isolated_process.py):
# an image is scaled down to a JPEG; a PDF of at most 5 pages is cut to its
# first 3 (a longer one is not read). One at a time per API process: the
# server has little memory and no swap, and live calls run beside it. A
# file waits for its turn (bounded only by the caller's own deadline:
# another request being busy is no reason to drop a file), then has
# ``_DECODE_LIMIT_S`` from its start; past that its process is killed.
# The providers' limits (Bedrock requests up to 20 MB, at most 100 PDF
# pages) are far above what is sent.
_DECODES = 1
_DECODE_LIMIT_S = 10.0
# The least time left at which a file is still sent to the model.
_MIN_SEND_S = 1.0
_MAX_DECODED_BYTES = 8 * 1024 * 1024
# The first pages of a PDF of at most 10 MB; 12 MB is 16 MB in base64,
# under Bedrock's 20 MB request limit.
_MAX_PDF_BYTES = 12 * 1024 * 1024
# One semaphore per event loop (tests run several loops; the API runs one).
_decode_slots: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()

_client: anthropic.AsyncAnthropic | anthropic.AsyncAnthropicBedrock | None = None


def document_reader_model() -> str:
    """``DOCUMENT_READER_MODEL``, else ``ANTHROPIC_BACKUP_MODEL``."""
    return settings.document_reader_model or settings.anthropic_backup_model


def _models() -> list[tuple[str, dict[str, str] | None]]:
    """The models to try, in order, each with its thinking-off value (None:
    the model cannot turn thinking off, so none is sent). Each id once, at
    its first place."""
    chain = [
        document_reader_model(),
        settings.anthropic_backup_model,
        settings.anthropic_model,
    ]
    out: list[tuple[str, dict[str, str] | None]] = []
    for model in chain:
        if model and model not in {m for m, _ in out}:
            out.append((model, thinking_off(model)))
    return out


# Phrases of a 400 or 424 that is about the model, not the file. Probed on
# Bedrock eu-central-1 on 2026-11-17 (text only, no document): an unknown
# id, a base id that needs an inference profile, and Sonnet 5.5 refusing
# thinking "disabled". "not supported on this model" is the API's wording
# for a parameter a model does not take (not probed). Whole phrases only:
# "... supported by this model" can be about the file (its size).
_MODEL_ERRORS = (
    "the provided model identifier is invalid",
    "with on-demand throughput",
    "to turn thinking off on this model",
    "not supported on this model",
)


def _next_model_may_help(exc: anthropic.APIStatusError) -> bool:
    """True when the error is about this model, not about the request: the
    next model may then answer. Rate limits are set per model (Bedrock and
    Anthropic's API). A 400, or Bedrock's 424 (a model error, also given
    when the model fails on the file), is about the model only with a
    phrase in ``_MODEL_ERRORS``. Any other 400 or 424, and a 413, is about
    the file or the request: the document goes to no other model."""
    status = exc.status_code
    if status in (403, 404, 429) or status >= 500:
        return True
    text = str(exc.message).lower()
    return status in (400, 424) and any(p in text for p in _MODEL_ERRORS)


def document_reader_configured() -> bool:
    """True when a model id and a way to reach it are set."""
    return bool(document_reader_model()) and bool(
        settings.anthropic_bedrock_region or settings.anthropic_api_key
    )


def _get_client() -> anthropic.AsyncAnthropic | anthropic.AsyncAnthropicBedrock:
    """One client per process. No retries: the caller has a short time limit
    and fails open."""
    global _client
    if _client is None:
        if settings.anthropic_bedrock_region:
            _client = bedrock_client(settings.anthropic_bedrock_region)
        else:
            _client = anthropic.AsyncAnthropic(
                api_key=settings.anthropic_api_key, max_retries=0
            )
    return _client


async def _run_decoder(content_type: str, data: bytes, limit_s: float) -> bytes:
    """``document_image.py`` in a credential-free child process."""
    return await run_isolated(
        "hailhq.core.providers.llm.document_image",
        content_type,
        stdin=data,
        timeout_s=limit_s,
        max_output=(
            _MAX_PDF_BYTES if content_type == "application/pdf" else _MAX_DECODED_BYTES
        ),
    )


async def _decode_image(content_type: str, data: bytes, deadline: float) -> bytes:
    """Waits for a free decode, then gives it ``_DECODE_LIMIT_S``, or what is
    left of the read's time when less. With under ``_MIN_SEND_S`` left, it
    does not start."""
    loop = asyncio.get_running_loop()
    slots = _decode_slots.get(loop)
    if slots is None:
        slots = _decode_slots[loop] = asyncio.Semaphore(_DECODES)
    async with slots:
        left = deadline - loop.time()
        if left < _MIN_SEND_S:
            raise TimeoutError("no time left to decode")
        return await _run_decoder(content_type, data, min(_DECODE_LIMIT_S, left))


def _file_block(content_type: str, data: bytes) -> dict[str, Any]:
    source = {
        "type": "base64",
        "media_type": content_type,
        "data": base64.b64encode(data).decode(),
    }
    if content_type == "application/pdf":
        return {"type": "document", "source": source}
    return {"type": "image", "source": source}


async def read_document(
    *,
    content_type: str,
    data: bytes,
    prompt: str,
    schema: dict[str, Any],
    timeout_s: float,
    on_send: Callable[[], None] | None = None,
) -> dict[str, Any] | None:
    """The model's answer to ``prompt`` about the file, as JSON that matches
    ``schema`` (structured output). None when the reader is not configured,
    the file type is not readable or over the limits, or the call fails,
    times out or is refused: the caller then goes on without it.
    ``on_send`` runs just before the file goes to the model: from then on
    the read is used, whatever happens to the call (an error, a timeout, a
    cancellation). A file stopped before that (not readable, over the
    limits, not decoded) never uses one; a fallback model never uses a
    second one. ``timeout_s`` is the whole budget: the model calls get what
    the decode left of it."""
    if not document_reader_configured() or content_type not in READABLE_TYPES:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    try:
        # A PDF over 5 pages, or an image over the limits, fails here: no
        # read is used.
        data = await _decode_image(content_type, data, deadline)
        if content_type != "application/pdf":
            content_type = "image/jpeg"
        # Everything that can fail here, before anything leaves: the client,
        # the request and its time.
        client = _get_client()
        models = _models()
        # Thinking off where the model allows it (each model's own value, in
        # ``models``): fast, and the task is reading, not reasoning.
        request = {
            "max_tokens": _MAX_TOKENS,
            "output_config": {
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
            "messages": [
                {
                    "role": "user",
                    "content": [
                        _file_block(content_type, data),
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }
        left = deadline - loop.time()
        if left < _MIN_SEND_S:
            # Too little time for any answer: do not use a read on it.
            logger.warning("document read skipped: no time left")
            return None
        # The read is used from here on, whatever happens to the calls.
        if on_send is not None:
            on_send()
    except Exception as exc:
        # Fail open: no warning, no prefill. Never the message: it can quote
        # the request.
        logger.warning("document read failed (%s)", type(exc).__name__)
        return None
    response = None
    for index, (model, thinking) in enumerate(models):
        if index:
            left = deadline - loop.time()
            if left < _MIN_SEND_S:
                logger.warning("document read: no time left for try %d", index)
                return None
        try:
            extra = {"thinking": thinking} if thinking is not None else {}
            response = await client.messages.create(
                **request, **extra, model=model, timeout=left
            )
            break
        except (anthropic.APITimeoutError, TimeoutError):
            # A slow model: another one would not finish in time either.
            logger.warning("document read timed out (try %d)", index)
            return None
        except anthropic.APIConnectionError as exc:
            # The model could not be reached: the next one.
            logger.warning(
                "document read failed (%s, try %d)", type(exc).__name__, index
            )
        except anthropic.APIStatusError as exc:
            logger.warning(
                "document read failed (%s %d, try %d)",
                type(exc).__name__,
                exc.status_code,
                index,
            )
            if not _next_model_may_help(exc):
                # The file or the request: no other model gets the document.
                return None
        except Exception as exc:
            logger.warning(
                "document read failed (%s, try %d)", type(exc).__name__, index
            )
            return None
    if response is None:
        return None
    if response.stop_reason != "end_turn":
        logger.warning("document read stopped early (%s)", response.stop_reason)
        return None
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        answer = json.loads(text)
    except ValueError:
        logger.warning("document read returned no JSON")
        return None
    return answer if isinstance(answer, dict) else None


def text_reader_configured(model: str | None = None) -> bool:
    """True when ``model`` (default ``ANTHROPIC_BACKUP_MODEL``) and a way to
    reach it are set."""
    if model is None:
        model = settings.anthropic_backup_model
    return bool(model) and bool(
        settings.anthropic_bedrock_region or settings.anthropic_api_key
    )


async def read_text(
    *,
    prompt: str,
    schema: dict[str, Any],
    timeout_s: float,
    max_tokens: int = _MAX_TOKENS,
    failures: list[str] | None = None,
    system: str | None = None,
    pdf: bytes | None = None,
    model: str | None = None,
) -> dict[str, Any] | None:
    """The answer of ``model`` (default ``ANTHROPIC_BACKUP_MODEL``) to a text
    ``prompt``, as JSON that matches ``schema``. One try. ``pdf`` (when
    given) is a PDF the model reads before the prompt, already cut small by
    the caller. ``system`` (when given) holds the instructions, so
    ``prompt`` can be untrusted data alone. None when
    it is not configured, or the call fails, times out, stops early or gives
    no JSON: the caller goes on without it. On a failure, ``failures``
    (when given) gets why:
    ``error`` (the call failed or timed out: a try again may help),
    ``stopped`` (the answer stopped early, such as at ``max_tokens``) or
    ``json``. Logs only the exception type, never the prompt or the
    answer."""

    def failed(why: str) -> None:
        if failures is not None:
            failures.append(why)

    if not text_reader_configured(model):
        return None
    if model is None:
        model = settings.anthropic_backup_model
    thinking = thinking_off(model)
    try:
        response = await _get_client().messages.create(
            model=model,
            max_tokens=max_tokens,
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
            messages=[
                {
                    "role": "user",
                    "content": [
                        *([_file_block("application/pdf", pdf)] if pdf else []),
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            timeout=timeout_s,
            **({"thinking": thinking} if thinking is not None else {}),
            **({"system": system} if system is not None else {}),
        )
    except anthropic.APIStatusError as exc:
        logger.warning("text read failed (%s %d)", type(exc).__name__, exc.status_code)
        failed("error")
        return None
    except Exception as exc:
        logger.warning("text read failed (%s)", type(exc).__name__)
        failed("error")
        return None
    if response.stop_reason != "end_turn":
        logger.warning("text read stopped early (%s)", response.stop_reason)
        failed("stopped")
        return None
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        answer = json.loads(text)
    except ValueError:
        logger.warning("text read returned no JSON")
        failed("json")
        return None
    if not isinstance(answer, dict):
        failed("json")
        return None
    return answer
