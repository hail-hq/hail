"""Learns which request options an Anthropic model refuses, from the API's
own answer, so Hail keeps no list of what each model takes.

Hail asks for a fast answer: ``output_config.effort`` "low" and thinking
off. Not every model takes both. A model that refuses one answers HTTP 400
and names it. Probed on 2026-12-03, with the same text on Anthropic's API
and on Amazon Bedrock (eu-central-1):

- Haiku 4.5: "This model does not support the effort parameter."
- Sonnet 5.5: "To turn thinking off on this model, send "thinking":
  {"type": "between_tools"} instead of {"type": "disabled"}. ..."
- Opus 5.5: '"thinking.type.disabled" is not supported for this model.
  Use "thinking.type.adaptive" and "output_config.effort" ...' and
  '"thinking.type.between_tools" is not supported for this model.'

``RefusedOptionsMiddleware`` is an Anthropic SDK client middleware (the
hook the SDK's own refusal fallback uses). It sees the request before the
Bedrock client rewrites it, so one rule serves both platforms. On such a
400 it sends the same request again with that option changed: effort is
left out; thinking moves to the next value of ``_THINKING_OFF``, then is
left out. Only these probed refusal texts count: any other 400 passes
through. Once a changed request succeeds, the change is kept for that model
id for the rest of the process, so later requests are right the first time.
A retry's limit for each phase (connect, write, each read) is the time left
of the request's own timeout (a streamed request keeps the caller's value
for the gap between chunks), and there is no retry when under
``_MIN_RETRY_S`` is left. Anthropic's Models API reports these
capabilities too, but Bedrock does not serve it.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2

__all__ = [
    "HTTP_TIMEOUT",
    "REFUSED_OPTIONS",
    "RefusedOptionsMiddleware",
    "api_client",
    "http_client",
]

logger = logging.getLogger(__name__)

# Thinking-off values, tried in this order. After the last one, thinking is
# left out (the model's own default).
_THINKING_OFF = ("disabled", "between_tools")

# The probed refusal texts (lower case). ``{sent}`` is the thinking type
# the request sent.
_EFFORT_REFUSED = "does not support the effort parameter"
_THINKING_REFUSED = (
    '"thinking.type.{sent}" is not supported',
    'instead of {{"type": "{sent}"}}',
)

# A retry needs at least this much of the request's timeout left.
_MIN_RETRY_S = 1.0
# The clock for that budget; tests replace it.
_clock: Callable[[], float] = time.monotonic

# The LiveKit Anthropic plugin's own HTTP settings (livekit-plugins-anthropic
# 1.8.8, ``llm.py``). The timeout is the client default, used only by a
# request that sets none: the voicebot and the document reader pass their
# own per request, which httpx applies to each phase (connect, each read).
# The pool keeps connections 120 s, so a pause in a call does not cost a new
# TLS handshake on the next turn (the SDK keeps them 5 s).
HTTP_TIMEOUT = httpx2.Timeout(5.0, read=30.0)
_LIMITS = httpx2.Limits(
    max_connections=1000, max_keepalive_connections=100, keepalive_expiry=120
)

# The model id -> its changes: ``effort`` False (leave effort out) and/or
# ``thinking`` (the thinking-off value it takes, or None to leave it out).
_learned: dict[str, dict[str, Any]] = {}


def _thinking_off_type(body: dict[str, Any]) -> str | None:
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") in _THINKING_OFF:
        return thinking["type"]
    return None


def _without_effort(body: dict[str, Any]) -> dict[str, Any]:
    body = dict(body)
    output_config = {
        k: v for k, v in body.get("output_config", {}).items() if k != "effort"
    }
    if output_config:
        body["output_config"] = output_config
    else:
        body.pop("output_config", None)
    return body


def _with_thinking(body: dict[str, Any], value: str | None) -> dict[str, Any]:
    body = dict(body)
    if value is None:
        body.pop("thinking", None)
    else:
        body["thinking"] = {"type": value}
    return body


def _has_effort(body: dict[str, Any]) -> bool:
    output_config = body.get("output_config")
    return isinstance(output_config, dict) and "effort" in output_config


def _apply(body: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """The body with the model's known changes. Only a thinking-off value is
    replaced: a request that asks for thinking keeps it."""
    if changes.get("effort") is False and _has_effort(body):
        body = _without_effort(body)
    if "thinking" in changes and _thinking_off_type(body) is not None:
        body = _with_thinking(body, changes["thinking"])
    return body


def _fix(body: dict[str, Any], message: str) -> tuple[dict[str, Any], str, Any] | None:
    """The body without the option the 400 refuses, with the change to
    keep, or None when the 400 is not one of the probed refusals."""
    text = message.lower()
    sent = _thinking_off_type(body)
    if sent is not None and any(p.format(sent=sent) in text for p in _THINKING_REFUSED):
        index = _THINKING_OFF.index(sent) + 1
        value = _THINKING_OFF[index] if index < len(_THINKING_OFF) else None
        return _with_thinking(body, value), "thinking", value
    if _has_effort(body) and _EFFORT_REFUSED in text:
        return _without_effort(body), "effort", False
    return None


async def _error_message(response: Any) -> str:
    """The error text of a 400: ``error.message`` on Anthropic's API,
    ``message`` on Bedrock."""
    try:
        data = json.loads(await response.http_response.aread())
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    message = error.get("message") if isinstance(error, dict) else data.get("message")
    return message if isinstance(message, str) else ""


def _budget(request: anthropic.APIRequest) -> float | None:
    """The request's own timeout in seconds, or None when it has no single
    number (then the client's timeout applies to retries, unchanged)."""
    timeout = request.timeout
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return None
    return float(timeout)


class RefusedOptionsMiddleware(anthropic.Middleware):
    """Sends a Messages request again without the option a model refused,
    and remembers that for the model. Any other request or error passes
    through unchanged."""

    async def handle_async(
        self, request: anthropic.APIRequest, call_next: anthropic.AsyncCallNext
    ) -> Any:
        body = request.json
        if (
            request.method.lower() != "post"
            or request.url.split("?", 1)[0] != "/v1/messages"
            or not isinstance(body, dict)
            or not isinstance(body.get("model"), str)
        ):
            return await call_next(request)
        model = body["model"]
        budget = _budget(request)
        started = _clock()
        sent = _apply(body, _learned.get(model, {}))
        if sent != body:
            request = request.copy(body=sent)
        fixes: dict[str, Any] = {}
        # Each fix removes an option or moves thinking one step, so this
        # ends: at most effort plus every thinking-off value.
        for _ in range(len(_THINKING_OFF) + 2):
            response = await call_next(request)
            if response.http_response.status_code != 400:
                break
            fix = _fix(sent, await _error_message(response))
            if fix is None:
                break
            sent, key, value = fix
            if budget is None:
                request = request.copy(body=sent)
            else:
                left = budget - (_clock() - started)
                if left < _MIN_RETRY_S:
                    # Too little of the caller's time left: the caller gets
                    # the 400, and its own fallback goes on.
                    break
                # httpx limits each phase (connect, write, each read), not
                # the whole request. The retry's phases get only the time
                # left, so it gives up sooner than a first try would. A
                # stream's read limit is the gap between chunks: it keeps
                # the caller's value, so a small remainder does not cut a
                # streamed answer short.
                read = budget if body.get("stream") else left
                request = request.copy(
                    body=sent, timeout=httpx2.Timeout(left, read=read)
                )
            fixes[key] = value
        if fixes and response.http_response.is_success:
            _remember(model, fixes)
        return response


def _remember(model: str, fixes: dict[str, Any]) -> None:
    """Adds this request's fixes to what is known for the model. Merged, so
    requests running at the same time do not undo each other."""
    known = _learned.get(model, {})
    merged = {**known, **fixes}
    if merged != known:
        _learned[model] = merged
        logger.warning(
            "anthropic model %s refused a request option; sending %s from now on",
            model,
            merged,
        )


REFUSED_OPTIONS = RefusedOptionsMiddleware()


def http_client(
    transport: httpx2.AsyncBaseTransport | None = None,
) -> anthropic.DefaultAsyncHttpxClient:
    """The SDK's HTTP client with the LiveKit plugin's limits. ``transport``
    is for tests (``hailhq.core.testing.anthropic``). httpx ignores
    ``limits`` when a transport is passed, so tests with one do not use
    the production connection pool."""
    extra = {} if transport is None else {"transport": transport}
    return anthropic.DefaultAsyncHttpxClient(
        timeout=HTTP_TIMEOUT, limits=_LIMITS, **extra
    )


def api_client(
    api_key: str, *, transport: httpx2.AsyncBaseTransport | None = None
) -> anthropic.AsyncAnthropic:
    """A client for Anthropic's API with ``REFUSED_OPTIONS`` and the plugin's
    HTTP settings. No retries: the callers fall back to another model
    instead. ``transport`` is for tests."""
    return anthropic.AsyncAnthropic(
        api_key=api_key,
        max_retries=0,
        timeout=HTTP_TIMEOUT,
        http_client=http_client(transport),
        middleware=[REFUSED_OPTIONS],
    )
