"""``apply_agent_defaults``: a call that changes the agent's language, and a
saved agent voice that no longer validates.

No database. Hail's voice list is mocked. The key-by-key merge itself is
covered in ``test_calls_api.py`` (``test_agent_voice_config_merges_key_by_key``).
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from hailhq.api.routes.calls import InvalidAgentVoice, apply_agent_defaults
from hailhq.core import voice_catalog
from hailhq.core.approved_voices import ACCENTS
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


async def test_unknown_keys_in_the_saved_agent_voice_are_ignored() -> None:
    """A key the voice settings no longer have must not break the call."""
    agent = _agent({"voice_id": "agent-voice", "retired_setting": "x"})
    merged = await apply_agent_defaults(_call(), agent)
    assert merged.voice_config.voice_id == "agent-voice"


async def test_call_language_replaces_an_invalid_saved_language() -> None:
    agent = _agent({"language": "xx"})
    merged = await apply_agent_defaults(_call(voice_config={"language": "de"}), agent)
    assert merged.voice_config.language == "de"


async def test_invalid_saved_agent_voice_raises_a_clear_error() -> None:
    agent = _agent({"voice_id": "agent-voice", "language": "xx"})
    with pytest.raises(InvalidAgentVoice) as exc:
        await apply_agent_defaults(_call(), agent)
    assert exc.value.fields == ["language"]


def _voice_list(monkeypatch, voices: list[dict], *, hail_voice=True) -> None:
    """Hail's voice list for the call's language, and whether the agent's
    voice is one of Hail's voices at all."""
    monkeypatch.setattr(
        voice_catalog,
        "voice_catalogue",
        AsyncMock(return_value={"voices": voices, "partial": False}),
    )
    monkeypatch.setattr(
        voice_catalog, "is_hail_voice", AsyncMock(return_value=hail_voice)
    )
    monkeypatch.setattr(voice_catalog, "is_preset_voice", AsyncMock(return_value=True))


async def _new_language(saved: dict) -> tuple:
    merged = await apply_agent_defaults(
        _call(voice_config={"language": "fr"}), _agent({**saved, "language": "en"})
    )
    vc = merged.voice_config
    return vc.voice_id, vc.voice_provider, vc.language


async def test_a_voice_the_list_has_in_the_new_language_is_kept(monkeypatch) -> None:
    _voice_list(monkeypatch, [{"provider": "cartesia", "id": "c-1"}])
    saved = {"voice_id": "c-1", "voice_provider": "cartesia"}
    assert await _new_language(saved) == ("c-1", "cartesia", "fr")


async def test_a_multilingual_preset_voice_is_kept(monkeypatch) -> None:
    """The list marks a preset provider multilingual: every one of its voices
    speaks the language, not only the one the list shows."""
    _voice_list(
        monkeypatch, [{"provider": "gemini", "id": "Charon", "multilingual": True}]
    )
    saved = {"voice_id": "Kore", "voice_provider": "gemini"}
    assert await _new_language(saved) == ("Kore", "gemini", "fr")


async def test_an_accent_voice_takes_the_default_voice(monkeypatch) -> None:
    """An accent voice is made for its own language, though its provider is
    multilingual."""
    _voice_list(
        monkeypatch, [{"provider": "gemini", "id": "Charon", "multilingual": True}]
    )
    for accent in ("en-GB", "es-MX"):
        voice = next(a for a in ACCENTS if a.locale == accent).voices[0]
        saved = {"voice_id": voice.voice_id, "voice_provider": voice.provider}
        assert await _new_language(saved) == (None, None, "fr")


async def test_an_accent_voice_stays_in_its_own_language(monkeypatch) -> None:
    """A call that moves to the accent's base language keeps the voice."""
    _voice_list(monkeypatch, [])
    voice = next(a for a in ACCENTS if a.locale == "fr-CA").voices[0]
    saved = {"voice_id": voice.voice_id, "voice_provider": voice.provider}
    assert await _new_language(saved) == (voice.voice_id, "gemini", "fr")


async def test_a_voice_of_one_language_takes_the_default_voice(monkeypatch) -> None:
    _voice_list(monkeypatch, [{"provider": "cartesia", "id": "c-2"}])
    saved = {"voice_id": "c-1", "voice_provider": "cartesia"}
    assert await _new_language(saved) == (None, None, "fr")


async def test_a_voice_not_in_the_list_is_kept(monkeypatch) -> None:
    """A voice on the workspace's own key: Hail cannot tell, so it stays and
    the own-key voice check decides."""
    _voice_list(monkeypatch, [], hail_voice=False)
    saved = {"voice_id": "own-1", "voice_provider": "cartesia"}
    assert await _new_language(saved) == ("own-1", "cartesia", "fr")


async def test_a_list_that_does_not_answer_takes_the_default_voice(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        voice_catalog, "voice_catalogue", AsyncMock(side_effect=ValueError("down"))
    )
    saved = {"voice_id": "c-1", "voice_provider": "cartesia"}
    assert await _new_language(saved) == (None, None, "fr")
