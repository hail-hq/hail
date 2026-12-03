"""The house Anthropic LLM, through the LiveKit plugin and the SDK up to the
HTTP transport: a model that refuses effort (Haiku 4.5) still answers the
turn, and the next turn sends one request without effort."""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx2
import pytest
from hailhq.core.config import settings
from hailhq.core.providers.llm import refused_options
from hailhq.core.providers.llm.refused_options import REFUSED_OPTIONS
from hailhq.voicebot import pipeline
from livekit.agents.llm import ChatContext

EFFORT_REFUSED = "This model does not support the effort parameter."


def _sse() -> str:
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-4-5",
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
            "delta": {"type": "text_delta", "text": "Hello"},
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


@pytest.fixture(autouse=True)
def _fresh() -> None:
    refused_options._learned.clear()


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


async def test_house_llm_drops_effort_a_model_refuses(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "effort" in body.get("output_config", {}):
            return httpx2.Response(
                400,
                json={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": EFFORT_REFUSED,
                    },
                },
            )
        return httpx2.Response(
            200, text=_sse(), headers={"content-type": "text/event-stream"}
        )

    def client(api_key: str) -> anthropic.AsyncAnthropic:
        return anthropic.AsyncAnthropic(
            api_key=api_key,
            max_retries=0,
            middleware=[REFUSED_OPTIONS],
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
        )

    monkeypatch.setattr(settings, "anthropic_bedrock_region", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-test-placeholder")
    monkeypatch.setattr(pipeline, "api_client", client)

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
