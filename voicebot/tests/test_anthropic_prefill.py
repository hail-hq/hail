"""Exercise the Anthropic plugin and Bedrock SDK up to the HTTP request."""

from __future__ import annotations

import json

import httpx2
import pytest
from hailhq.voicebot import pipeline
from livekit.agents import APIConnectOptions
from livekit.agents.llm import (
    ChatContext,
    FunctionCall,
    FunctionCallOutput,
    function_tool,
)


@function_tool
async def lookup() -> str:
    """Look up the requested time."""
    return "Tuesday"


@pytest.mark.parametrize(
    ("model", "ending", "expected_roles"),
    [
        (
            "eu.anthropic.claude-haiku-5-5",
            "assistant",
            ["user", "assistant", "user", "assistant", "user"],
        ),
        (
            "global.anthropic.claude-sonnet-5-5-v1:0",
            "assistant",
            ["user", "assistant", "user", "assistant", "user"],
        ),
        (
            "eu.anthropic.claude-haiku-5-5",
            "tool_result",
            ["user", "assistant", "user"],
        ),
        (
            "eu.anthropic.claude-haiku-4-5-20251001-v1:0",
            "assistant",
            ["user", "assistant", "user", "assistant"],
        ),
    ],
)
async def test_anthropic_serializes_chat_without_unsupported_prefill(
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

    context = ChatContext()
    context.add_message(role="system", content="Keep replies short.")
    context.add_message(role="user", content="When is it?")
    context.items.extend(
        [
            FunctionCall(call_id="tool-1", name="lookup", arguments="{}"),
            FunctionCallOutput(call_id="tool-1", output="Tuesday", is_error=False),
        ]
    )
    if ending == "assistant":
        context.add_message(
            role="assistant", content="I found a time.", interrupted=True
        )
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
        async with pipeline.house_anthropic(model).chat(
            chat_ctx=context,
            tools=[lookup],
            conn_options=APIConnectOptions(max_retry=0),
        ) as stream:
            await stream.collect()

    (body,) = requests
    messages = body["messages"]
    assert [message["role"] for message in messages] == expected_roles
    assert messages[1]["content"][0]["type"] == "tool_use"
    assert messages[1]["content"][0]["id"] == "tool-1"
    assert messages[2]["content"][0]["type"] == "tool_result"
    assert messages[2]["content"][0]["tool_use_id"] == "tool-1"
    if ending == "assistant":
        assert messages[3]["content"][0]["text"] == "I found a time."
    if len(messages) == 5:
        assert messages[-1]["content"] == [{"type": "text", "text": "."}]
    assert context.to_dict() == original
