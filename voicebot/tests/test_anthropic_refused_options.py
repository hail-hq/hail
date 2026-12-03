"""The house Anthropic LLM gets the core clients, on both platforms: the
refused-options middleware (a model that refuses effort or a thinking-off
value gets the request again without it) and the plugin's HTTP settings.

A streamed turn runs through the LiveKit plugin, the SDK and the
middleware up to the HTTP transport (``hailhq.core.testing.anthropic``).
The middleware's own cases are in
core/tests/providers/test_llm_refused_options.py."""

from __future__ import annotations

from typing import Any

import pytest
from hailhq.core.config import settings
from hailhq.core.providers.llm import refused_options
from hailhq.core.providers.llm.refused_options import (
    HTTP_TIMEOUT,
    REFUSED_OPTIONS,
    api_client,
)
from hailhq.core.testing.anthropic import api_error, mock_transport, sse_reply
from hailhq.voicebot import pipeline
from livekit.agents.llm import ChatContext

EFFORT_REFUSED = "This model does not support the effort parameter."


@pytest.fixture(autouse=True)
def _fresh(monkeypatch) -> None:
    monkeypatch.setattr(refused_options, "_learned", {})


@pytest.mark.parametrize("region", ["", "eu-central-1"])
def test_house_llm_uses_the_core_client(monkeypatch, region: str) -> None:
    monkeypatch.setattr(settings, "anthropic_bedrock_region", region)
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-test-placeholder")
    llm = pipeline.house_anthropic("claude-haiku-4-5")
    client = llm._client
    assert REFUSED_OPTIONS in client.middleware
    assert client.timeout == HTTP_TIMEOUT
    assert client.max_retries == 0


async def _turn(llm: Any) -> str:
    ctx = ChatContext.empty()
    ctx.add_message(role="system", content="Be brief.")
    ctx.add_message(role="user", content="Hi")
    text = ""
    async with llm.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                text += chunk.delta.content
    return text


async def test_turn_answers_when_the_model_refuses_effort(monkeypatch) -> None:
    """Haiku 4.5 refuses effort: turn 1 still answers, after one refused
    request; turn 2 sends one request without effort."""
    seen: list[dict[str, Any]] = []

    def handle(body: dict[str, Any]) -> tuple[int, dict[str, Any] | str]:
        if "effort" in body.get("output_config", {}):
            return 400, api_error(EFFORT_REFUSED)
        return 200, sse_reply("Hello")

    monkeypatch.setattr(settings, "anthropic_bedrock_region", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-test-placeholder")
    monkeypatch.setattr(
        pipeline,
        "api_client",
        lambda key: api_client(key, transport=mock_transport(handle, seen)),
    )

    llm = pipeline.house_anthropic("claude-haiku-4-5")
    assert await _turn(llm) == "Hello"
    assert len(seen) == 2
    assert seen[0]["output_config"] == {"effort": "low"}
    assert "output_config" not in seen[1]
    assert seen[1]["thinking"] == {"type": "disabled"}

    seen.clear()
    assert await _turn(llm) == "Hello"
    assert len(seen) == 1
    assert "output_config" not in seen[0]
