"""The house Anthropic LLM gets the core clients, on both platforms: the
refused-options middleware (a model that refuses effort or a thinking-off
value gets the request again without it) and the plugin's HTTP settings.

The middleware itself is tested against the SDK in
core/tests/providers/test_llm_refused_options.py."""

from __future__ import annotations

import pytest
from hailhq.core.config import settings
from hailhq.core.providers.llm.refused_options import HTTP_TIMEOUT, REFUSED_OPTIONS
from hailhq.voicebot import pipeline


@pytest.mark.parametrize("region", ["", "eu-central-1"])
def test_house_llm_uses_the_core_client(monkeypatch, region: str) -> None:
    monkeypatch.setattr(settings, "anthropic_bedrock_region", region)
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-test-placeholder")
    llm = pipeline.house_anthropic("claude-haiku-4-5")
    client = llm._client
    assert REFUSED_OPTIONS in client.middleware
    assert client.timeout == HTTP_TIMEOUT
    assert client.max_retries == 0
