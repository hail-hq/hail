"""The refused-options middleware: a model that refuses effort or a
thinking-off value gets the request again without it, and keeps that.

The 400 texts are the ones Anthropic's API and Bedrock returned on
2026-12-03. Requests run through the real SDK clients up to the HTTP
transport."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
from hailhq.core.providers.llm import refused_options
from hailhq.core.providers.llm.bedrock import bedrock_client
from hailhq.core.providers.llm.refused_options import REFUSED_OPTIONS

EFFORT_REFUSED = "This model does not support the effort parameter."
DISABLED_REFUSED_OPUS = (
    '"thinking.type.disabled" is not supported for this model. Use '
    '"thinking.type.adaptive" and "output_config.effort" to control thinking '
    "behavior."
)
BETWEEN_TOOLS_REFUSED = '"thinking.type.between_tools" is not supported for this model.'
DISABLED_REFUSED_SONNET = (
    'To turn thinking off on this model, send "thinking": {"type": '
    '"between_tools"} instead of {"type": "disabled"}. The model does not think '
    "before responding. The short updates it writes between tool calls come "
    "back as thinking blocks."
)

MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}

FAST = {
    "output_config": {"effort": "low"},
    "thinking": {"type": "disabled"},
}


@pytest.fixture(autouse=True)
def _fresh() -> None:
    refused_options._learned.clear()


Handler = Callable[[dict[str, Any]], str | None]


def _api_body(message: str) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": message},
    }


def _transport(refuse: Handler, seen: list[dict[str, Any]], bedrock: bool) -> Any:
    """Answers 400 with ``refuse(body)`` when it returns a text, else 200."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append(body)
        text = refuse(body)
        if text is None:
            return httpx2.Response(200, json=MESSAGE)
        return httpx2.Response(
            400, json={"message": text} if bedrock else _api_body(text)
        )

    return httpx2.MockTransport(handle)


def _api(refuse: Handler, seen: list[dict[str, Any]]) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        middleware=[REFUSED_OPTIONS],
        http_client=httpx2.AsyncClient(transport=_transport(refuse, seen, False)),
    )


def _bedrock(
    refuse: Handler, seen: list[dict[str, Any]]
) -> anthropic.AsyncAnthropicBedrock:
    return anthropic.AsyncAnthropicBedrock(
        aws_region="eu-central-1",
        aws_access_key="test",
        aws_secret_key="test",
        max_retries=0,
        middleware=[REFUSED_OPTIONS],
        http_client=httpx2.AsyncClient(transport=_transport(refuse, seen, True)),
    )


async def _send(client: Any, model: str, **extra: Any) -> None:
    await client.messages.create(
        model=model,
        max_tokens=16,
        messages=[{"role": "user", "content": "hi"}],
        **extra,
    )


def _no_effort(body: dict[str, Any]) -> str | None:
    if "effort" in body.get("output_config", {}):
        return EFFORT_REFUSED
    return None


def _opus(body: dict[str, Any]) -> str | None:
    kind = body.get("thinking", {}).get("type")
    if kind == "disabled":
        return DISABLED_REFUSED_OPUS
    if kind == "between_tools":
        return BETWEEN_TOOLS_REFUSED
    return None


@pytest.mark.parametrize("make", [_api, _bedrock])
async def test_effort_refused_is_left_out_and_kept(make: Any) -> None:
    seen: list[dict[str, Any]] = []
    client = make(_no_effort, seen)
    schema = {"type": "json_schema", "schema": {"type": "object"}}
    await _send(
        client,
        "claude-haiku-4-5",
        output_config={"effort": "low", "format": schema},
        thinking={"type": "disabled"},
    )
    assert len(seen) == 2
    # The retry keeps everything else, including the structured output.
    assert seen[1]["output_config"] == {"format": schema}
    assert seen[1]["thinking"] == {"type": "disabled"}

    seen.clear()
    await _send(client, "claude-haiku-4-5", **FAST)
    assert len(seen) == 1
    assert "output_config" not in seen[0]
    assert seen[0]["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize("make", [_api, _bedrock])
async def test_thinking_off_moves_on_until_the_model_takes_it(make: Any) -> None:
    """Opus 5.5 refuses both thinking-off values; its refusal also names
    ``output_config.effort``, which must stay."""
    seen: list[dict[str, Any]] = []
    client = make(_opus, seen)
    await _send(client, "claude-opus-5-5", **FAST)
    assert [b.get("thinking") for b in seen] == [
        {"type": "disabled"},
        {"type": "between_tools"},
        None,
    ]
    assert all(b["output_config"] == {"effort": "low"} for b in seen)

    seen.clear()
    await _send(client, "claude-opus-5-5", **FAST)
    assert len(seen) == 1
    assert "thinking" not in seen[0]
    assert seen[0]["output_config"] == {"effort": "low"}


async def test_sonnet_moves_to_between_tools_on_bedrock() -> None:
    seen: list[dict[str, Any]] = []

    def sonnet(body: dict[str, Any]) -> str | None:
        if body.get("thinking", {}).get("type") == "disabled":
            return DISABLED_REFUSED_SONNET
        return None

    client = _bedrock(sonnet, seen)
    await _send(client, "eu.anthropic.claude-sonnet-5-5", **FAST)
    assert seen[-1]["thinking"] == {"type": "between_tools"}
    assert refused_options._learned == {
        "eu.anthropic.claude-sonnet-5-5": {"thinking": "between_tools"}
    }


async def test_changes_are_per_model() -> None:
    seen: list[dict[str, Any]] = []

    def haiku_45_only(body: dict[str, Any]) -> str | None:
        return _no_effort(body) if body["model"] == "claude-haiku-4-5" else None

    client = _api(haiku_45_only, seen)
    await _send(client, "claude-haiku-4-5", **FAST)
    seen.clear()
    await _send(client, "claude-haiku-5-5", **FAST)
    assert seen == [{**seen[0], **FAST}]


async def test_other_400_passes_through_and_teaches_nothing() -> None:
    seen: list[dict[str, Any]] = []
    client = _api(lambda body: "messages: text content blocks must be non-empty", seen)
    with pytest.raises(anthropic.BadRequestError):
        await _send(client, "claude-haiku-4-5", **FAST)
    assert len(seen) == 1
    assert refused_options._learned == {}


async def test_other_400_on_a_stream_still_raises_with_its_message() -> None:
    """The voicebot streams. The middleware reads the 400 body; the caller
    must still get the API's error and text."""
    seen: list[dict[str, Any]] = []
    client = _api(lambda body: "messages: text content blocks must be non-empty", seen)
    with pytest.raises(anthropic.BadRequestError) as raised:
        await client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=16,
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            **FAST,
        )
    assert "text content blocks must be non-empty" in str(raised.value)
    assert len(seen) == 1
    assert refused_options._learned == {}


async def test_nothing_kept_when_the_retry_fails_too() -> None:
    """Effort refused, then the retry fails for another reason: no change
    is kept."""
    seen: list[dict[str, Any]] = []

    def refuse(body: dict[str, Any]) -> str:
        return _no_effort(body) or "messages: text content blocks must be non-empty"

    client = _api(refuse, seen)
    with pytest.raises(anthropic.BadRequestError):
        await _send(client, "claude-haiku-4-5", **FAST)
    assert len(seen) == 2
    assert refused_options._learned == {}


@pytest.mark.parametrize(
    "text",
    [
        "output_config.effort: Input should be 'low', 'medium', 'high', 'xhigh' or 'max'",
        "effort can't change mid-conversation with thinking disabled",
        (
            "thinking blocks in the latest assistant message cannot be modified; "
            'thinking was "disabled"'
        ),
    ],
)
async def test_a_400_that_only_mentions_an_option_is_not_learned(text: str) -> None:
    """Only the probed refusal texts count, not a word in another error."""
    seen: list[dict[str, Any]] = []
    client = _api(lambda body: text, seen)
    with pytest.raises(anthropic.BadRequestError):
        await _send(client, "claude-haiku-4-5", **FAST)
    assert len(seen) == 1
    assert refused_options._learned == {}


def _timed(
    refuse: Handler, seen: list[dict[str, Any]], timeouts: list[dict[str, float]]
) -> anthropic.AsyncAnthropic:
    """An API client that records each request's timeouts (connect, read,
    write, pool)."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append(body)
        timeouts.append(dict(request.extensions["timeout"]))
        text = refuse(body)
        if text is None:
            return httpx2.Response(200, json=MESSAGE)
        return httpx2.Response(400, json=_api_body(text))

    return anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        middleware=[REFUSED_OPTIONS],
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    )


@pytest.fixture
def clock(monkeypatch) -> None:
    """Each read of the middleware's clock moves it 0.5 s."""
    now = iter(x * 0.5 for x in range(100))
    monkeypatch.setattr(refused_options, "_clock", lambda: next(now))


async def test_a_retry_gets_only_the_time_left(clock) -> None:
    seen: list[dict[str, Any]] = []
    timeouts: list[dict[str, float]] = []
    client = _timed(_no_effort, seen, timeouts)
    await _send(client, "claude-haiku-4-5", timeout=10.0, **FAST)
    assert len(seen) == 2
    assert timeouts[0]["connect"] == timeouts[0]["read"] == 10.0
    # 0.5 s passed: connect and send get the rest; reads keep 10 s, so a
    # small remainder never limits the gap between streamed chunks.
    assert timeouts[1] == {"connect": 9.5, "read": 10.0, "write": 9.5, "pool": 9.5}


async def test_each_retry_counts_from_the_first_send(clock) -> None:
    """Two retries (Opus 5.5 refuses both thinking-off values): the second
    gets the budget minus all time since the first send, counted once."""
    seen: list[dict[str, Any]] = []
    timeouts: list[dict[str, float]] = []
    client = _timed(_opus, seen, timeouts)
    await _send(client, "claude-opus-5-5", timeout=10.0, **FAST)
    assert [t["connect"] for t in timeouts] == [10.0, 9.5, 9.0]
    assert [t["read"] for t in timeouts] == [10.0, 10.0, 10.0]


async def test_no_retry_when_too_little_time_is_left(clock) -> None:
    """The caller gets the 400 and its own fallback goes on; nothing kept."""
    seen: list[dict[str, Any]] = []
    timeouts: list[dict[str, float]] = []
    client = _timed(_no_effort, seen, timeouts)
    with pytest.raises(anthropic.BadRequestError):
        await _send(client, "claude-haiku-4-5", timeout=1.2, **FAST)
    assert len(seen) == 1
    assert refused_options._learned == {}


async def test_changes_merge_and_warn_once(caplog) -> None:
    """A request keeps what another request learned for the same model, and
    the same change is not logged twice."""
    refused_options._learned["claude-x"] = {"thinking": "between_tools"}
    seen: list[dict[str, Any]] = []
    client = _api(_no_effort, seen)
    with caplog.at_level("WARNING", logger=refused_options.__name__):
        await _send(client, "claude-x", **FAST)
        refused_options._remember("claude-x", {"effort": False})
    assert refused_options._learned["claude-x"] == {
        "thinking": "between_tools",
        "effort": False,
    }
    assert seen[0]["thinking"] == {"type": "between_tools"}
    assert len(caplog.records) == 1
    assert "claude-x" in caplog.records[0].getMessage()


async def test_a_request_without_fixes_writes_nothing() -> None:
    seen: list[dict[str, Any]] = []
    client = _api(lambda body: None, seen)
    await _send(client, "claude-haiku-5-5", **FAST)
    assert refused_options._learned == {}


def test_clients_keep_the_plugin_http_settings(monkeypatch) -> None:
    """Connections stay open 120 s between turns (the SDK default is 5 s)."""
    built: list[dict[str, Any]] = []

    def http_client(**kwargs: Any) -> httpx2.AsyncClient:
        built.append(kwargs)
        return httpx2.AsyncClient()

    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient", http_client)
    clients = [refused_options.api_client("test"), bedrock_client("eu-central-1")]
    plugin_limits = httpx2.Limits(
        max_connections=1000, max_keepalive_connections=100, keepalive_expiry=120
    )
    assert [kwargs["limits"] for kwargs in built] == [plugin_limits, plugin_limits]
    for client in clients:
        assert client.timeout == httpx2.Timeout(5.0, read=30.0)
        assert REFUSED_OPTIONS in client.middleware


async def test_a_request_that_asks_for_thinking_keeps_it() -> None:
    seen: list[dict[str, Any]] = []
    client = _api(_opus, seen)
    await _send(client, "claude-opus-5-5", **FAST)
    seen.clear()
    await _send(client, "claude-opus-5-5", thinking={"type": "adaptive"})
    assert seen[0]["thinking"] == {"type": "adaptive"}


async def test_streamed_request_is_retried() -> None:
    """The voicebot streams: the 400 comes before any event."""
    seen: list[dict[str, Any]] = []
    events = [
        (
            "message_start",
            {"type": "message_start", "message": {**MESSAGE, "content": []}},
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hi"},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    sse = "".join(
        f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events
    )

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "effort" in body.get("output_config", {}):
            return httpx2.Response(400, json=_api_body(EFFORT_REFUSED))
        return httpx2.Response(
            200, text=sse, headers={"content-type": "text/event-stream"}
        )

    client = anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        middleware=[REFUSED_OPTIONS],
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    )
    stream = await client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=16,
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
        **FAST,
    )
    texts = [e.delta.text async for e in stream if e.type == "content_block_delta"]
    assert texts == ["hi"]
    assert len(seen) == 2
    assert "output_config" not in seen[1]


async def test_other_endpoints_pass_through() -> None:
    calls: list[str] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(400, json=_api_body(EFFORT_REFUSED))

    client = anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        middleware=[REFUSED_OPTIONS],
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    )
    with pytest.raises(anthropic.BadRequestError):
        await client.messages.count_tokens(
            model="claude-haiku-4-5",
            messages=[{"role": "user", "content": "hi"}],
            output_config={"effort": "low"},
        )
    assert calls == ["/v1/messages/count_tokens"]
