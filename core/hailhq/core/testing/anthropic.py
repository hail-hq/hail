"""A fake Anthropic API for tests. ``mock_transport`` goes into the real
client (``api_client(key, transport=...)``), so a service's tests run the
SDK and the refused-options middleware without importing the provider SDK
or its HTTP client themselves."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2

__all__ = ["api_error", "mock_transport", "sse_reply"]

# The request body -> (HTTP status, answer). A dict answer is sent as JSON,
# a str answer as a server-sent event stream (``sse_reply``).
Handler = Callable[[dict[str, Any]], tuple[int, dict[str, Any] | str]]


def mock_transport(
    handle: Handler,
    seen: list[dict[str, Any]] | None = None,
    requests: list[httpx2.Request] | None = None,
) -> httpx2.MockTransport:
    """Answers each request with ``handle(body)``; appends each body to
    ``seen`` and each raw request (path, timeouts) to ``requests`` when
    given."""

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if seen is not None:
            seen.append(body)
        if requests is not None:
            requests.append(request)
        status, answer = handle(body)
        if isinstance(answer, str):
            return httpx2.Response(
                status, text=answer, headers={"content-type": "text/event-stream"}
            )
        return httpx2.Response(status, json=answer)

    return httpx2.MockTransport(respond)


def api_error(message: str) -> dict[str, Any]:
    """The body of an Anthropic API 400."""
    return {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": message},
    }


def sse_reply(text: str, model: str = "claude-test") -> str:
    """A streamed Messages answer with one text block."""
    message = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 0},
    }
    events = [
        {"type": "message_start", "message": message},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
