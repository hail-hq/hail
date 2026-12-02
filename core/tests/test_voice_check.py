"""``check_voice_settings``: one check for a voice and a language.

The providers are mocked: ``voice_found`` and ``elevenlabs_model_languages``
are the only network calls.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.core import voice_check
from hailhq.core.config import settings
from hailhq.core.models import OrgProviderConfig
from hailhq.core.voice_check import check_voice_settings

NOT_FOUND = "We could not find this voice. Pick another voice."


def _row(layer: str, provider: str, *, fallback: bool = False, **params):
    return OrgProviderConfig(
        layer=layer,
        provider=provider,
        params=params,
        fallback_enabled=fallback,
        is_active=True,
        encrypted_api_key=None,
    )


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://provider.test/voices/v")
    return httpx.HTTPStatusError(
        "error", request=request, response=httpx.Response(code, request=request)
    )


@pytest.fixture(autouse=True)
def house_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cartesia_api_key", "house-c")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "eleven_api_key", "house-e")
    monkeypatch.setattr(settings, "elevenlabs_model", "eleven_turbo_v2_5")
    monkeypatch.setattr(settings, "cartesia_model_languages", {})


@pytest.fixture()
def models(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """ElevenLabs models: every supported language unless a test says not."""
    lookup = AsyncMock(return_value=frozenset(voice_check.SUPPORTED_LANGUAGES))
    monkeypatch.setattr(voice_check, "elevenlabs_model_languages", lookup)
    return lookup


def _voices(monkeypatch: pytest.MonkeyPatch, **by_provider) -> AsyncMock:
    """Each provider answers True (has the voice), False (no such voice) or
    raises (no answer). A provider left out has the voice."""

    async def answer(provider, voice_id, key):
        outcome = by_provider.get(provider, True)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    found = AsyncMock(side_effect=answer)
    monkeypatch.setattr(voice_check, "voice_found", found)
    return found


async def _ask(rows, language, voice_id=None):
    return await check_voice_settings(rows, language, voice_id, ask_provider=True)


# --- the workspace's own provider (no network) ------------------------------


async def test_workspace_voice_provider_without_fallback_cannot_speak_it() -> None:
    rows = {"tts": _row("tts", "elevenlabs")}
    problem = await check_voice_settings(rows, "th")
    assert problem is not None
    assert problem.field == "language"
    assert "Thai" in problem.message
    assert "elevenlabs" not in problem.message.lower()


async def test_workspace_speech_recognition_without_fallback_cannot_hear_it() -> None:
    rows = {"stt": _row("stt", "speechmatics")}
    problem = await check_voice_settings(rows, "te")
    assert problem is not None
    assert problem.field == "language"
    assert "speechmatics" not in problem.message.lower()


async def test_fallback_on_lets_the_language_through() -> None:
    rows = {"tts": _row("tts", "elevenlabs", fallback=True)}
    assert await check_voice_settings(rows, "th") is None


async def test_no_language_checks_no_language(monkeypatch, models) -> None:
    found = _voices(monkeypatch)
    assert await _ask({"tts": _row("tts", "elevenlabs")}, None, "voice-1") is None
    models.assert_not_awaited()
    found.assert_awaited_once()


async def test_without_ask_provider_no_provider_is_asked(monkeypatch, models) -> None:
    found = _voices(monkeypatch, cartesia=False, elevenlabs=False)
    assert await check_voice_settings({}, "fr", "voice-1") is None
    found.assert_not_awaited()
    models.assert_not_awaited()


# --- the voice model ---------------------------------------------------------


async def test_workspace_voice_model_that_cannot_speak_it(monkeypatch, models) -> None:
    monkeypatch.setattr(settings, "cartesia_model_languages", {"custom": ["en"]})
    _voices(monkeypatch)
    rows = {"tts": _row("tts", "cartesia", model="custom")}
    problem = await _ask(rows, "fr", "voice-1")
    assert problem is not None and problem.field == "language"
    assert "French" in problem.message
    assert "cartesia" not in problem.message.lower()


async def test_workspace_elevenlabs_model_that_cannot_speak_it(
    monkeypatch, models
) -> None:
    models.return_value = frozenset({"en"})
    _voices(monkeypatch)
    rows = {"tts": _row("tts", "elevenlabs", model="eleven_turbo_v2_5")}
    problem = await _ask(rows, "fr")
    assert problem is not None and problem.field == "language"
    models.assert_awaited_once_with("eleven_turbo_v2_5", "house-e")


async def test_model_list_that_does_not_answer_lets_it_through(
    monkeypatch, models
) -> None:
    models.side_effect = httpx.ConnectError("down")
    _voices(monkeypatch)
    rows = {"tts": _row("tts", "elevenlabs")}
    assert await _ask(rows, "fr", "voice-1") is None


async def test_unreviewed_cartesia_model_is_not_judged(monkeypatch, models) -> None:
    _voices(monkeypatch)
    rows = {"tts": _row("tts", "cartesia", model="unreviewed-model")}
    assert await _ask(rows, "fr", "voice-1") is None


async def test_fallback_on_with_a_model_that_cannot_speak_it_uses_house(
    monkeypatch, models
) -> None:
    monkeypatch.setattr(settings, "cartesia_model_languages", {"custom": ["en"]})
    found = _voices(monkeypatch)
    rows = {"tts": _row("tts", "cartesia", fallback=True, model="custom")}
    assert await _ask(rows, "fr", "voice-1") is None
    # The house providers, whose models speak French, are asked too.
    assert {c.args[2] for c in found.await_args_list} >= {"house-c", "house-e"}


# --- the voice exists --------------------------------------------------------


async def test_voice_no_serving_provider_has_is_refused(monkeypatch, models) -> None:
    _voices(monkeypatch, cartesia=False, elevenlabs=False)
    problem = await _ask({}, "fr", "voice-1")
    assert problem is not None
    assert problem.field == "voice_id"
    assert problem.message == NOT_FOUND


async def test_voice_one_house_provider_has_passes(monkeypatch, models) -> None:
    _voices(monkeypatch, cartesia=False, elevenlabs=True)
    assert await _ask({}, "fr", "voice-1") is None


async def test_voice_only_at_a_provider_that_cannot_speak_it_is_refused(
    monkeypatch, models
) -> None:
    """Thai has one house voice provider: a voice only the other has fails."""
    found = _voices(monkeypatch, cartesia=False, elevenlabs=True)
    problem = await _ask({}, "th", "voice-1")
    assert problem is not None and problem.message == NOT_FOUND
    assert [c.args[0] for c in found.await_args_list] == ["cartesia"]


async def test_workspace_provider_is_the_only_one_asked(monkeypatch, models) -> None:
    found = _voices(monkeypatch, elevenlabs=False)
    rows = {"tts": _row("tts", "elevenlabs", model="eleven_turbo_v2_5")}
    problem = await _ask(rows, "fr", "voice-1")
    assert problem is not None and problem.field == "voice_id"
    found.assert_awaited_once_with("elevenlabs", "voice-1", "house-e")


async def test_workspace_provider_with_fallback_also_asks_house(
    monkeypatch, models
) -> None:
    _voices(monkeypatch, elevenlabs=False, cartesia=True)
    rows = {"tts": _row("tts", "elevenlabs", fallback=True)}
    assert await _ask(rows, "fr", "voice-1") is None


@pytest.mark.parametrize(
    "failure",
    [
        _status_error(503),
        _status_error(429),
        _status_error(401),
        httpx.ConnectError("down"),
        ValueError("bad json"),
        TimeoutError(),
    ],
)
async def test_provider_that_does_not_answer_lets_it_through(
    monkeypatch, models, failure
) -> None:
    _voices(monkeypatch, cartesia=False, elevenlabs=failure)
    assert await _ask({}, "fr", "voice-1") is None


async def test_slow_provider_is_cut_off_and_lets_it_through(
    monkeypatch, models
) -> None:
    monkeypatch.setattr(voice_check, "VOICE_CHECK_TIMEOUT_SECONDS", 0.01)

    async def slow(*_args):
        await asyncio.sleep(1)
        return False

    monkeypatch.setattr(voice_check, "voice_found", slow)
    assert await _ask({}, "fr", "voice-1") is None


async def test_no_house_key_asks_nothing(monkeypatch, models) -> None:
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    found = _voices(monkeypatch, cartesia=False, elevenlabs=False)
    assert await _ask({}, "fr", "voice-1") is None
    found.assert_not_awaited()


async def test_voice_id_no_provider_accepts_is_refused(monkeypatch, models) -> None:
    found = _voices(monkeypatch)
    problem = await _ask({}, "fr", "not a voice id!")
    assert problem is not None and problem.message == NOT_FOUND
    found.assert_not_awaited()


# --- no language, and which provider has the voice ---------------------------


async def test_voice_with_no_language_is_still_looked_up(monkeypatch, models) -> None:
    """No language anywhere: the call speaks English, so the voice must exist."""
    found = _voices(monkeypatch, cartesia=False, elevenlabs=False)
    problem = await _ask({}, None, "voice-1")
    assert problem is not None and problem.message == NOT_FOUND
    assert sorted(c.args[0] for c in found.await_args_list) == [
        "cartesia",
        "elevenlabs",
    ]
    models.assert_not_awaited()


async def test_language_only_with_house_providers_asks_no_model_list(
    monkeypatch, models
) -> None:
    found = _voices(monkeypatch)
    assert await _ask({}, "es") is None
    models.assert_not_awaited()
    found.assert_not_awaited()


async def test_voice_only_in_the_workspace_account_blames_the_model(
    monkeypatch, models
) -> None:
    """Fallback on, the workspace model lacks the language, and only the
    workspace's own account has the voice: the model is the problem."""
    models.return_value = frozenset({"en"})
    monkeypatch.setattr(settings, "eleven_api_key", "")
    calls = []

    async def answer(provider, voice_id, key):
        calls.append((provider, key))
        return key == "own-key"

    monkeypatch.setattr(voice_check, "voice_found", AsyncMock(side_effect=answer))
    monkeypatch.setattr(
        voice_check,
        "provider_cipher",
        lambda: type("C", (), {"decrypt": lambda s, v: "own-key"})(),
    )
    row = _row("tts", "elevenlabs", fallback=True, model="m")
    row.encrypted_api_key = b"x"
    problem = await _ask({"tts": row}, "fr", "cloned-voice")
    assert problem is not None and problem.field == "language"
    assert ("elevenlabs", "own-key") in calls


@pytest.mark.parametrize(
    ("own_has_it", "house_has_it", "expected"),
    [
        (True, False, "language"),  # only the workspace model, which lacks it
        (False, True, None),  # the house chain speaks it
        (False, False, "voice_id"),
    ],
)
async def test_which_provider_has_the_voice_decides(
    monkeypatch, models, own_has_it, house_has_it, expected
) -> None:
    monkeypatch.setattr(settings, "cartesia_model_languages", {"custom": ["en"]})
    monkeypatch.setattr(settings, "eleven_api_key", "")
    found = AsyncMock(side_effect=[own_has_it, house_has_it])
    monkeypatch.setattr(voice_check, "voice_found", found)
    rows = {"tts": _row("tts", "cartesia", fallback=True, model="custom")}
    problem = await _ask(rows, "fr", "voice-1")
    assert (problem.field if problem else None) == expected
    assert found.await_count == 2


async def test_voice_only_at_a_house_model_that_lacks_it_is_not_found(
    monkeypatch, models
) -> None:
    """No workspace voice provider: never point at a workspace model."""
    models.return_value = frozenset({"en"})
    _voices(monkeypatch, cartesia=False, elevenlabs=True)
    problem = await _ask({}, "fr", "voice-1")
    assert problem is not None and problem.message == NOT_FOUND


async def test_bad_voice_id_shape_reads_no_model_list(monkeypatch, models) -> None:
    _voices(monkeypatch)
    rows = {"tts": _row("tts", "elevenlabs")}
    problem = await _ask(rows, "fr", "not a voice id!")
    assert problem is not None and problem.field == "voice_id"
    models.assert_not_awaited()
