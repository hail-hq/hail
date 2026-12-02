"""``apply_agent_defaults``: a call placed with a saved agent.

Pure model tests, no database: the request is merged over the agent the
way ``POST /v1/calls`` does it before any gate runs.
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


def test_call_language_keeps_the_agent_voice() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "fr"})
    merged = apply_agent_defaults(_call(voice_config={"language": "de"}), agent)
    assert merged.voice_config.voice_id == "agent-voice"
    assert merged.voice_config.language == "de"


def test_call_voice_id_wins_and_agent_language_stays() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "fr"})
    merged = apply_agent_defaults(_call(voice_config={"voice_id": "call-voice"}), agent)
    assert merged.voice_config.voice_id == "call-voice"
    assert merged.voice_config.language == "fr"


def test_call_sending_both_fields_wins_on_both() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "fr"})
    merged = apply_agent_defaults(
        _call(voice_config={"voice_id": "call-voice", "language": "es"}), agent
    )
    assert merged.voice_config.voice_id == "call-voice"
    assert merged.voice_config.language == "es"


def test_explicit_null_voice_id_clears_the_agent_voice() -> None:
    """A field the call sends explicitly wins, null included: null means the
    workspace's default voice for this call."""
    agent = _agent({"voice_id": "agent-voice", "language": "fr"})
    merged = apply_agent_defaults(
        _call(voice_config={"voice_id": None, "language": "de"}), agent
    )
    assert merged.voice_config.voice_id is None
    assert merged.voice_config.language == "de"


def test_empty_or_omitted_voice_config_uses_the_agent_one() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "fr"})
    for call in (_call(), _call(voice_config={})):
        merged = apply_agent_defaults(call, agent)
        assert merged.voice_config.voice_id == "agent-voice"
        assert merged.voice_config.language == "fr"


def test_agent_without_voice_settings_takes_the_call_fields() -> None:
    merged = apply_agent_defaults(_call(voice_config={"language": "de"}), _agent({}))
    assert merged.voice_config.voice_id is None
    assert merged.voice_config.language == "de"


def test_unknown_keys_in_the_saved_agent_voice_are_ignored() -> None:
    """A key the voice settings no longer have must not break the call."""
    agent = _agent({"voice_id": "agent-voice", "retired_setting": "x"})
    merged = apply_agent_defaults(_call(voice_config={"language": "de"}), agent)
    assert merged.voice_config.voice_id == "agent-voice"
    assert merged.voice_config.language == "de"


def test_call_language_replaces_an_invalid_saved_language() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "xx"})
    merged = apply_agent_defaults(_call(voice_config={"language": "de"}), agent)
    assert merged.voice_config.language == "de"


def test_invalid_saved_agent_voice_raises_a_clear_error() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "xx"})
    with pytest.raises(InvalidAgentVoice) as exc:
        apply_agent_defaults(_call(), agent)
    assert exc.value.fields == ["language"]
