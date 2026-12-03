"""Exercise the Anthropic plugin and SDK up to the HTTP request: a request
never ends with an assistant turn (prefill), on any Claude model."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from hailhq.voicebot import pipeline
from hailhq.voicebot.pipeline import ResolvedLayer
from livekit.agents import APIConnectOptions
from livekit.agents.llm import (
    ChatContext,
    FunctionCall,
    FunctionCallOutput,
    function_tool,
)

# Roles after the system prompt and the first user turn: the tool call, its
# result, and then whatever ends the context.
INJECTED = ["user", "assistant", "user", "assistant", "user"]
TOOL_RESULT_END = ["user", "assistant", "user"]
USER_END = ["user", "assistant", "user", "assistant", "user"]


@function_tool
async def lookup() -> str:
    """Look up the requested time."""
    return "Tuesday"


def _context(ending: str) -> ChatContext:
    context = ChatContext()
    context.add_message(role="system", content="Keep replies short.")
    context.add_message(role="user", content="When is it?")
    context.items.extend(
        [
            FunctionCall(call_id="tool-1", name="lookup", arguments="{}"),
            FunctionCallOutput(call_id="tool-1", output="Tuesday", is_error=False),
        ]
    )
    if ending in ("assistant", "user"):
        context.add_message(
            role="assistant", content="I found a time.", interrupted=True
        )
    if ending == "user":
        context.add_message(role="user", content="Which day?")
    return context


async def _collect(llm: Any, context: ChatContext) -> None:
    async with llm.chat(
        chat_ctx=context,
        tools=[lookup],
        conn_options=APIConnectOptions(max_retry=0),
    ) as stream:
        await stream.collect()


def _assert_roles(body: dict, ending: str, expected_roles: list[str]) -> None:
    messages = body["messages"]
    assert [message["role"] for message in messages] == expected_roles
    assert messages[1]["content"][0]["type"] == "tool_use"
    assert messages[1]["content"][0]["id"] == "tool-1"
    assert messages[2]["content"][0]["type"] == "tool_result"
    assert messages[2]["content"][0]["tool_use_id"] == "tool-1"
    if ending in ("assistant", "user"):
        assert messages[3]["content"][0]["text"] == "I found a time."
    if ending == "user":
        assert messages[-1]["content"][-1]["text"] == "Which day?"
    elif expected_roles == INJECTED:
        assert messages[-1]["content"] == [{"type": "text", "text": "."}]


def _record_requests(llm: Any, requests: list[dict]) -> None:
    """Point the LLM's own first-party client at a mock transport."""

    def record(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200, content=b"", headers={"content-type": "text/event-stream"}
        )

    llm._client = llm._client.with_options(
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(record))
    )


@pytest.mark.parametrize(
    ("model", "ending", "expected_roles"),
    [
        ("eu.anthropic.claude-haiku-5-5", "assistant", INJECTED),
        ("global.anthropic.claude-sonnet-5-5-v1:0", "assistant", INJECTED),
        ("eu.anthropic.claude-opus-5-5", "assistant", INJECTED),
        ("eu.anthropic.claude-sonnet-4-6", "assistant", INJECTED),
        # An unknown future model id gets the same trailing user turn.
        ("eu.anthropic.claude-sonnet-6", "assistant", INJECTED),
        ("eu.anthropic.claude-haiku-5-5", "tool_result", TOOL_RESULT_END),
        ("eu.anthropic.claude-haiku-5-5", "user", USER_END),
        # An older model that accepts prefill gets the same turn.
        ("eu.anthropic.claude-haiku-4-5-20251001-v1:0", "assistant", INJECTED),
    ],
)
async def test_bedrock_request_never_ends_with_unsupported_prefill(
    monkeypatch, model, ending, expected_roles
) -> None:
    requests = []

    def record(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            content=b"",
            headers={"content-type": "application/vnd.amazon.eventstream"},
        )

    context = _context(ending)
    original = context.to_dict()

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "test-bearer")
    monkeypatch.delenv("ANTHROPIC_BEDROCK_BASE_URL", raising=False)
    # The SDK builds its default transport before with_options replaces it.
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    async with (
        pipeline.bedrock_client("eu-central-1") as bedrock,
        bedrock.with_options(
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(record))
        ) as client,
    ):
        monkeypatch.setattr(
            pipeline.settings, "anthropic_bedrock_region", "eu-central-1"
        )
        monkeypatch.setattr(pipeline, "bedrock_client", lambda _: client)
        await _collect(pipeline.house_anthropic(model), context)

    (body,) = requests
    _assert_roles(body, ending, expected_roles)
    assert context.to_dict() == original


@pytest.mark.parametrize(
    ("model", "ending", "expected_roles"),
    [
        ("claude-sonnet-5-5", "assistant", INJECTED),
        ("claude-opus-5-5", "assistant", INJECTED),
        ("claude-sonnet-5-5", "user", USER_END),
        ("claude-haiku-4-5", "assistant", INJECTED),
    ],
)
async def test_first_party_house_request_never_ends_with_unsupported_prefill(
    monkeypatch, model, ending, expected_roles
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(pipeline.settings, "anthropic_bedrock_region", "")
    monkeypatch.setattr(pipeline.settings, "anthropic_api_key", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm = pipeline.house_anthropic(model)
    _record_requests(llm, requests)
    context = _context(ending)
    original = context.to_dict()

    await _collect(llm, context)

    (body,) = requests
    _assert_roles(body, ending, expected_roles)
    assert body["output_config"] == {"effort": "low"}
    assert context.to_dict() == original


@pytest.mark.parametrize(
    ("model", "ending", "expected_roles"),
    [
        ("claude-sonnet-4-6", "assistant", INJECTED),
        ("claude-opus-5-5", "assistant", INJECTED),
        ("claude-sonnet-6", "assistant", INJECTED),
        ("claude-sonnet-4-6", "user", USER_END),
        ("claude-haiku-4-5", "assistant", INJECTED),
    ],
)
async def test_workspace_anthropic_key_gets_the_same_rule(
    model, ending, expected_roles
) -> None:
    requests: list[dict] = []
    llm = pipeline.org_llm(
        ResolvedLayer(
            provider="anthropic",
            api_key="org-key",
            params={"model": model},
            fallback_enabled=False,
        )
    )
    _record_requests(llm, requests)

    await _collect(llm, _context(ending))

    (body,) = requests
    _assert_roles(body, ending, expected_roles)
    # The house speed settings stay on the house chain.
    assert "thinking" not in body
    assert "output_config" not in body
