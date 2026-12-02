"""The reasoning_effort each OpenAI model needs to take function tools."""

from __future__ import annotations

import pytest
from hailhq.core.providers.llm import reasoning
from hailhq.core.providers.llm.reasoning import base_model_id, tools_reasoning_effort

OPENAI = "https://api.openai.com/v1"


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("gpt-6-sol", "none"),
        ("gpt-6-luna", "none"),
        ("gpt-6.1-terra", "none"),
        ("gpt-5.6", "none"),
        ("gpt-5.6-sol", "none"),
        # A dated snapshot takes its base model's value.
        ("gpt-6-luna-2026-11-01", "none"),
        ("gpt-5.4-mini-2026-03-17", None),
        # Older models refuse the field: send nothing.
        ("gpt-4.1", None),
        ("gpt-5", None),
        ("o3", None),
        # No value makes Chat Completions take tools: send nothing.
        ("gpt-6.1-sol", None),
        ("gpt-6.2-astra", None),
    ],
)
def test_tools_reasoning_effort_per_model(model: str, effort: str | None) -> None:
    assert tools_reasoning_effort(model, OPENAI) == effort


def test_base_model_id_keeps_model_size() -> None:
    """Only the date goes: ``-mini`` is a different model."""
    assert base_model_id("gpt-5.4-mini") == "gpt-5.4-mini"
    assert base_model_id("gpt-5.4-2026-03-05") == "gpt-5.4"


@pytest.mark.parametrize(
    ("base_url", "effort"),
    [
        ("https://api.openai.com/v1", "none"),
        ("https://api.openai.com/v1/", "none"),
        ("https://API.OpenAI.com/v1", "none"),
        ("https://api.openai.com./v1", "none"),
        ("https://eu.api.openai.com/v1", "none"),
        ("https://eu.api.openai.com./v1", "none"),
        # Other hosts serve their own models under the same names.
        ("http://api.openai.com/v1", None),
        ("https://api.openai.com.example/v1", None),
        ("https://notapi.openai.com/v1", None),
        ("https://compatible.example/v1", None),
        ("not a url", None),
        ("", None),
    ],
)
def test_tools_reasoning_effort_only_on_openai(
    base_url: str, effort: str | None
) -> None:
    assert tools_reasoning_effort("gpt-6-sol", base_url) == effort


def test_unknown_model_warns_once_and_sends_nothing(caplog) -> None:
    """An unknown id never stops a call: no value, one warning per id."""
    reasoning._warned_models.clear()
    with caplog.at_level("WARNING", logger="hailhq.core.providers.llm.reasoning"):
        assert tools_reasoning_effort("gpt-7-sol", OPENAI) is None
        assert tools_reasoning_effort("gpt-7-sol", OPENAI) is None
        # Not OpenAI: other providers' model names never warn.
        assert (
            tools_reasoning_effort("llama-4", "https://compatible.example/v1") is None
        )
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert "gpt-7-sol" in warnings[0]
