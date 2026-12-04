"""The thinking value and output limit the house Anthropic client sends."""

import pytest
from hailhq.core.providers.llm.bedrock import bedrock_client
from hailhq.voicebot import pipeline
from hailhq.voicebot.pipeline import CALL_MAX_TOKENS, _FastAnthropicLLM
from livekit.plugins import anthropic as anthropic_plugin

SONNET = "eu.anthropic.claude-sonnet-5-5"
HAIKU = "eu.anthropic.claude-haiku-5-5"


@pytest.fixture
def sent(monkeypatch):
    """The extra request fields of each chat() call."""
    seen = []

    def chat(self, *, extra_kwargs=None, **kwargs):
        seen.append(extra_kwargs)

    monkeypatch.setattr(anthropic_plugin.LLM, "chat", chat)
    return seen


def bedrock_llm(model, **kwargs):
    client = bedrock_client("eu-central-1")
    return _FastAnthropicLLM(model=model, client=client, api_key="bedrock", **kwargs)


def test_sonnet_on_a_bedrock_call_gets_low_effort_and_no_thinking_value(sent):
    bedrock_llm(SONNET, call=True).chat(chat_ctx=None)
    assert sent == [{"output_config": {"effort": "low"}}]


def test_a_call_client_on_bedrock_gets_room_to_think():
    assert bedrock_llm(SONNET, call=True)._opts.max_tokens == CALL_MAX_TOKENS
    assert bedrock_llm(SONNET, call=True, max_tokens=300)._opts.max_tokens == 300
    assert bedrock_llm(SONNET)._opts.max_tokens != CALL_MAX_TOKENS


def test_sonnet_off_a_call_keeps_its_thinking_off_value(sent):
    bedrock_llm(SONNET).chat(chat_ctx=None)
    assert sent[0]["thinking"] == {"type": "between_tools"}
    assert sent[0]["output_config"] == {"effort": "low"}


def test_haiku_on_a_call_keeps_thinking_disabled(sent):
    bedrock_llm(HAIKU, call=True).chat(chat_ctx=None)
    assert sent[0]["thinking"] == {"type": "disabled"}


def test_a_call_on_anthropics_own_api_keeps_the_thinking_off_value(sent):
    llm = _FastAnthropicLLM(model="claude-sonnet-5-5", api_key="test", call=True)
    llm.chat(chat_ctx=None)
    assert sent[0]["thinking"] == {"type": "between_tools"}


def test_a_thinking_value_from_the_caller_wins(sent):
    llm = bedrock_llm(SONNET, call=True)
    llm.chat(chat_ctx=None, extra_kwargs={"thinking": {"type": "between_tools"}})
    assert sent[0]["thinking"] == {"type": "between_tools"}


def test_only_the_call_chain_marks_its_clients_and_gives_thinking_room(
    monkeypatch,
):
    monkeypatch.setattr(pipeline.settings, "anthropic_bedrock_region", "eu-central-1")
    monkeypatch.setattr(pipeline.settings, "anthropic_model", SONNET)
    monkeypatch.setattr(pipeline.settings, "anthropic_backup_model", "")
    monkeypatch.setattr(pipeline.settings, "openai_model", "")
    monkeypatch.setattr(pipeline.settings, "google_model", "")
    (on_call,) = pipeline._house_llms(call=True)
    (texting,) = pipeline._house_llms()
    assert on_call._call_values and on_call._opts.max_tokens == CALL_MAX_TOKENS
    assert not texting._call_values
    assert texting._opts.max_tokens != CALL_MAX_TOKENS


def test_build_llm_makes_call_clients_only_for_calls(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "anthropic_bedrock_region", "eu-central-1")
    monkeypatch.setattr(pipeline.settings, "anthropic_model", SONNET)
    monkeypatch.setattr(pipeline.settings, "anthropic_backup_model", "")
    monkeypatch.setattr(pipeline.settings, "openai_model", "")
    monkeypatch.setattr(pipeline.settings, "google_model", "")
    seen = []
    monkeypatch.setattr(
        pipeline, "_fallback_chain", lambda llms, **kwargs: seen.append(llms)
    )
    pipeline.build_llm(None, retry_on_chunk_sent=True)
    pipeline.build_llm(None)
    assert [llm._call_values for llms in seen for llm in llms] == [True, False]
