"""``apply_agent_defaults`` with a saved agent voice that no longer validates.

Pure model tests, no database. The key-by-key merge itself is covered in
``test_calls_api.py`` (``test_agent_voice_config_merges_key_by_key``).
"""

from __future__ import annotations

import uuid

import pytest
from hailhq.api.routes.calls import InvalidAgentVoice, apply_agent_defaults
from hailhq.core.models import Agent
from hailhq.core.schemas import CallCreate


def _agent(voice_config: dict) -> Agent:
    return Agent(
        organization_id=uuid.uuid4(),
        name="Front desk",
        system_prompt="Answer questions about opening hours.",
        first_message=None,
        ai_disclosure=True,
        recording_enabled=None,
        voice_config=voice_config,
        tools=None,
    )


def _call(**fields) -> CallCreate:
    return CallCreate.model_validate(
        {
            "to": "+14155550123",
            "recipient_consent": True,
            "agent_id": str(uuid.uuid4()),
            **fields,
        }
    )


def test_unknown_keys_in_the_saved_agent_voice_are_ignored() -> None:
    """A key the voice settings no longer have must not break the call."""
    agent = _agent({"voice_id": "agent-voice", "retired_setting": "x"})
    merged = apply_agent_defaults(_call(), agent)
    assert merged.voice_config.voice_id == "agent-voice"


def test_call_language_replaces_an_invalid_saved_language() -> None:
    agent = _agent({"language": "xx"})
    merged = apply_agent_defaults(_call(voice_config={"language": "de"}), agent)
    assert merged.voice_config.language == "de"


def test_invalid_saved_agent_voice_raises_a_clear_error() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "xx"})
    with pytest.raises(InvalidAgentVoice) as exc:
        apply_agent_defaults(_call(), agent)
    assert exc.value.fields == ["language"]
