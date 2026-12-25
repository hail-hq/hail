"""What each Claude request sends, so a call reads its prompt from the cache."""

import types

import anthropic
import pytest
from hailhq.core.providers.llm.bedrock import bedrock_client
from hailhq.voicebot import pipeline
from hailhq.voicebot.pipeline import (
    ResolvedLayer,
    _FastAnthropicLLM,
    build_llm,
    org_llm,
)
from livekit.agents import APIConnectOptions, APIError
from livekit.agents.llm import ChatContext, function_tool

CACHE = {"type": "ephemeral"}


@function_tool
async def find_ticket(number: str) -> str:
    """Find a ticket by its number."""
    return number


@function_tool
async def end_call() -> str:
    """End the call."""
    return ""


def _house(monkeypatch):
    client = bedrock_client("eu-central-1")
    return _FastAnthropicLLM(
        model="eu.anthropic.claude-sonnet-5-5",
        client=client,
        api_key="bedrock",
        caching="ephemeral",
        call=True,
    )


def _workspace(monkeypatch):
    return org_llm(
        ResolvedLayer(
            provider="anthropic",
            api_key="sk-test",
            params={"model": "claude-sonnet-5-5"},
            fallback_enabled=False,
        ),
        call=True,
    )


def _workspace_on_house_key(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "anthropic_api_key", "sk-house")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-house")
    return org_llm(
        ResolvedLayer(
            provider="anthropic",
            api_key=None,
            params={"model": "claude-sonnet-5-5"},
            fallback_enabled=False,
        ),
        call=True,
    )


@pytest.fixture(params=[_house, _workspace, _workspace_on_house_key])
def llm(request, monkeypatch):
    return request.param(monkeypatch)


async def _request(llm, **options) -> dict:
    """The request one ``chat`` sends, stopped before the network."""
    sent = []

    async def create(**kwargs):
        sent.append(kwargs)
        raise anthropic.AnthropicError("stop")

    llm._client.messages = types.SimpleNamespace(create=create)
    ctx = ChatContext.empty()
    ctx.add_message(role="system", content="You answer for Northgate Dental.")
    ctx.add_message(role="user", content="Hi, are you open today?")
    stream = llm.chat(
        chat_ctx=ctx, conn_options=APIConnectOptions(max_retry=0), **options
    )
    with pytest.raises(APIError):
        async for _ in stream:
            pass
    await stream.aclose()
    assert len(sent) == 1
    return sent[0]


async def test_a_reply_without_tools_keeps_the_cached_prompt(llm):
    tools = [find_ticket, end_call]
    turn = await _request(llm, tools=tools)
    no_tools = await _request(llm, tools=tools, tool_choice="none")
    assert turn["tools"][-1]["cache_control"] == CACHE
    assert turn["system"][-1]["cache_control"] == CACHE
    assert no_tools["tools"] == turn["tools"]
    assert no_tools["system"] == turn["system"]
    assert no_tools["tool_choice"] == {"type": "none"}


async def test_other_tool_choices_go_through_unchanged(llm):
    tools = [find_ticket, end_call]
    forced = await _request(llm, tools=tools, tool_choice="required")
    assert forced["tool_choice"] == {"type": "any"}
    auto = await _request(llm, tools=tools, tool_choice="auto")
    assert auto["tool_choice"] == {"type": "auto"}


async def test_no_tool_choice_without_tools(llm):
    # Anthropic refuses a tool_choice when the request has no tools.
    request = await _request(llm, tools=[], tool_choice="none")
    assert "tool_choice" not in request
    assert "tools" not in request


@pytest.mark.parametrize("call", [True, False])
async def test_a_workspace_model_caches_on_calls_only(call):
    org = ResolvedLayer(
        provider="anthropic",
        api_key="sk-test",
        params={"model": "claude-sonnet-5-5"},
        fallback_enabled=False,
    )
    llm = build_llm(None, org, retry_on_chunk_sent=call)
    request = await _request(llm, tools=[find_ticket, end_call])
    assert ("cache_control" in request["system"][-1]) is call
    assert ("cache_control" in request["tools"][-1]) is call
