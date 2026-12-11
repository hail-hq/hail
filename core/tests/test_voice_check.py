"""``language_problem`` and ``own_voice_problem``: the voice and language checks.

The providers are mocked: ``voice_found``, ``elevenlabs_model_languages`` and
``is_hail_voice`` are the only lookups.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.core import voice_check
from hailhq.core.config import settings
from hailhq.core.models import OrgProviderConfig
from hailhq.core.schemas import VoiceConfig
from hailhq.core.voice_check import language_problem, own_voice_problem

NOT_FOUND = "We could not find this voice. Pick another voice."


def _row(
    layer: str, provider: str, *, fallback: bool = False, key: bool = True, **params
):
    return OrgProviderConfig(
        layer=layer,
        provider=provider,
        params=params,
        fallback_enabled=fallback,
        is_active=True,
        encrypted_api_key="encrypted" if key else None,
    )


@pytest.fixture(autouse=True)
def setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "elevenlabs_model", "eleven_turbo_v2_5")
    monkeypatch.setattr(settings, "cartesia_model_languages", {})
    monkeypatch.setattr(
        voice_check,
        "provider_cipher",
        lambda: SimpleNamespace(decrypt=lambda _value: "own-key"),
    )


@pytest.fixture()
def models(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """ElevenLabs models: every supported language unless a test says not."""
    lookup = AsyncMock(return_value=frozenset(voice_check.SUPPORTED_LANGUAGES))
    monkeypatch.setattr(voice_check, "elevenlabs_model_languages", lookup)
    return lookup


@pytest.fixture()
def hail_voice(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Whether Hail offers the voice: False unless a test says otherwise."""
    lookup = AsyncMock(return_value=False)
    monkeypatch.setattr(voice_check, "is_hail_voice", lookup)
    return lookup


def _found(monkeypatch: pytest.MonkeyPatch, outcome) -> AsyncMock:
    """The workspace's provider: True (has the voice), False (no such voice)
    or an exception (no answer)."""
    if isinstance(outcome, BaseException):
        found = AsyncMock(side_effect=outcome)
    else:
        found = AsyncMock(return_value=outcome)
    monkeypatch.setattr(voice_check, "voice_found", found)
    return found


def _voice(voice_id=None, language=None, voice_provider=None) -> VoiceConfig:
    return VoiceConfig(
        voice_id=voice_id, language=language, voice_provider=voice_provider
    )


# --- language_problem: the workspace's speech providers (no network) --------


def test_workspace_voice_provider_without_fallback_cannot_speak_it() -> None:
    problem = language_problem({"tts": _row("tts", "elevenlabs")}, "th")
    assert problem is not None
    assert problem.field == "language"
    assert "Thai" in problem.message
    assert "elevenlabs" not in problem.message.lower()


def test_workspace_speech_recognition_without_fallback_cannot_hear_it() -> None:
    problem = language_problem({"stt": _row("stt", "speechmatics")}, "gu")
    assert problem is not None
    assert "Gujarati" in problem.message
    assert "speechmatics" not in problem.message.lower()


def test_fallback_on_lets_the_language_through() -> None:
    rows = {"tts": _row("tts", "elevenlabs", fallback=True)}
    assert language_problem(rows, "th") is None


def test_no_or_unknown_language_is_not_judged() -> None:
    rows = {"tts": _row("tts", "elevenlabs")}
    assert language_problem(rows, None) is None
    assert language_problem(rows, "xx") is None


# --- own_voice_problem: the workspace's own key -----------------------------


async def test_no_own_key_asks_nothing(monkeypatch, models) -> None:
    found = _found(monkeypatch, False)
    for rows in ({}, {"tts": _row("tts", "cartesia", key=False)}):
        assert await own_voice_problem(rows, _voice("v", "fr")) is None
    found.assert_not_awaited()


async def test_preset_provider_key_asks_nothing(monkeypatch, models) -> None:
    found = _found(monkeypatch, False)
    rows = {"tts": _row("tts", "gemini")}
    assert await own_voice_problem(rows, _voice("v", "fr")) is None
    found.assert_not_awaited()


async def test_own_voice_found_passes(monkeypatch, models) -> None:
    found = _found(monkeypatch, True)
    rows = {"tts": _row("tts", "cartesia")}
    assert await own_voice_problem(rows, _voice("v", "fr")) is None
    found.assert_awaited_once_with("cartesia", "v", "own-key")


async def test_own_voice_not_found_is_refused(monkeypatch, models, hail_voice) -> None:
    _found(monkeypatch, False)
    rows = {"tts": _row("tts", "elevenlabs")}
    problem = await own_voice_problem(rows, _voice("v", "fr"))
    assert problem is not None
    assert (problem.field, problem.message) == ("voice_id", NOT_FOUND)


async def test_voice_with_no_language_is_still_looked_up(
    monkeypatch, models, hail_voice
) -> None:
    _found(monkeypatch, False)
    rows = {"tts": _row("tts", "cartesia")}
    problem = await own_voice_problem(rows, _voice("v"))
    assert problem is not None and problem.field == "voice_id"
    models.assert_not_awaited()


async def test_another_providers_voice_is_left_to_hail(monkeypatch, models) -> None:
    """A voice saved for another provider goes to Hail's voices, which
    with_voice_provider checks."""
    found = _found(monkeypatch, False)
    rows = {"tts": _row("tts", "cartesia")}
    voice = _voice("Charon", "fr", voice_provider="gemini")
    assert await own_voice_problem(rows, voice) is None
    found.assert_not_awaited()


async def test_own_provider_that_does_not_answer_lets_it_through(
    monkeypatch, models
) -> None:
    _found(monkeypatch, httpx.ConnectError("down"))
    rows = {"tts": _row("tts", "cartesia")}
    assert await own_voice_problem(rows, _voice("v", "fr")) is None


async def test_slow_provider_is_cut_off_and_lets_it_through(
    monkeypatch, models
) -> None:
    async def slow(*_args):
        await asyncio.sleep(1)
        return False

    monkeypatch.setattr(voice_check, "voice_found", slow)
    monkeypatch.setattr(voice_check, "VOICE_CHECK_TIMEOUT_SECONDS", 0.01)
    rows = {"tts": _row("tts", "cartesia")}
    assert await own_voice_problem(rows, _voice("v", "fr")) is None


async def test_own_cartesia_model_that_cannot_speak_it(monkeypatch, models) -> None:
    found = _found(monkeypatch, True)
    monkeypatch.setattr(settings, "cartesia_model_languages", {"custom": ["en"]})
    rows = {"tts": _row("tts", "cartesia", model="custom")}
    problem = await own_voice_problem(rows, _voice(None, "fr"))
    assert problem is not None
    assert problem.field == "language"
    assert problem.message == (
        "Your workspace's voice model cannot speak French. Pick another "
        "language, or change the model in Call settings, Advanced."
    )
    found.assert_not_awaited()


async def test_own_elevenlabs_model_that_cannot_speak_it(monkeypatch, models) -> None:
    models.return_value = frozenset({"en"})
    rows = {"tts": _row("tts", "elevenlabs")}
    problem = await own_voice_problem(rows, _voice(None, "fr"))
    assert problem is not None and problem.field == "language"
    models.assert_awaited_once_with("eleven_turbo_v2_5", "own-key")


async def test_model_list_that_does_not_answer_lets_it_through(
    monkeypatch, models
) -> None:
    models.side_effect = httpx.ConnectError("down")
    rows = {"tts": _row("tts", "elevenlabs")}
    assert await own_voice_problem(rows, _voice(None, "fr")) is None


async def test_unreviewed_cartesia_model_is_not_judged(monkeypatch, models) -> None:
    rows = {"tts": _row("tts", "cartesia", model="sonic-unknown")}
    assert await own_voice_problem(rows, _voice(None, "fr")) is None


async def test_language_own_provider_cannot_speak_is_left_to_the_gate(
    monkeypatch, models
) -> None:
    """ElevenLabs cannot speak Thai: Hail's voices speak the call (fallback
    on), or language_problem refuses it (fallback off)."""
    found = _found(monkeypatch, False)
    for fallback in (True, False):
        rows = {"tts": _row("tts", "elevenlabs", fallback=fallback)}
        assert await own_voice_problem(rows, _voice("v", "th")) is None
    found.assert_not_awaited()


async def test_a_hail_voice_or_an_unknown_one_passes(
    monkeypatch, models, hail_voice
) -> None:
    """A voice Hail offers is never refused, nor one Hail's lists cannot
    place: a provider may not list a shared voice its key can speak."""
    _found(monkeypatch, False)
    for offered in (True, None):
        hail_voice.return_value = offered
        for fallback in (True, False):
            rows = {"tts": _row("tts", "cartesia", fallback=fallback)}
            assert await own_voice_problem(rows, _voice("v", "fr")) is None


async def test_fallback_on_with_a_voice_nobody_has_is_refused(
    monkeypatch, models, hail_voice
) -> None:
    _found(monkeypatch, False)
    rows = {"tts": _row("tts", "cartesia", fallback=True)}
    problem = await own_voice_problem(rows, _voice("v", "fr"))
    assert problem is not None and problem.field == "voice_id"
    hail_voice.assert_awaited_once_with(None, "v", "fr")


async def test_fallback_on_own_voice_whose_model_cannot_speak_it_blames_the_model(
    monkeypatch, models, hail_voice
) -> None:
    """The voice is in the workspace's account, but its model cannot speak the
    language and Hail's voices do not have it."""
    _found(monkeypatch, True)
    models.return_value = frozenset({"en"})
    rows = {"tts": _row("tts", "elevenlabs", fallback=True)}
    problem = await own_voice_problem(rows, _voice("v", "fr"))
    assert problem is not None and problem.field == "language"


async def test_unknown_language_is_not_judged(monkeypatch, models) -> None:
    found = _found(monkeypatch, False)
    rows = {"tts": _row("tts", "cartesia")}
    voice = VoiceConfig.model_construct(
        voice_id="v", voice_provider=None, language="xx"
    )
    assert await own_voice_problem(rows, voice) is None
    found.assert_not_awaited()


async def test_unreadable_own_key_asks_nothing(monkeypatch, models) -> None:
    def broken(_value):
        raise voice_check.InvalidToken()

    monkeypatch.setattr(
        voice_check, "provider_cipher", lambda: SimpleNamespace(decrypt=broken)
    )
    found = _found(monkeypatch, False)
    rows = {"tts": _row("tts", "cartesia")}
    assert await own_voice_problem(rows, _voice("v", "fr")) is None
    found.assert_not_awaited()
