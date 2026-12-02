"""``check_voice_settings``: one check for a voice and a language.

The provider is mocked: ``validate_voice_language`` is the only network call.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.core import voice_check
from hailhq.core.config import settings
from hailhq.core.models import OrgProviderConfig
from hailhq.core.voice_check import check_voice_settings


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


def _mock(monkeypatch: pytest.MonkeyPatch, **by_provider) -> AsyncMock:
    """Each provider answers with ``None`` (speaks it) or raises."""

    async def answer(provider, voice_id, model, key, language):
        outcome = by_provider.get(provider)
        if isinstance(outcome, BaseException):
            raise outcome

    check = AsyncMock(side_effect=answer)
    monkeypatch.setattr(voice_check, "validate_voice_language", check)
    return check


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


async def test_no_language_checks_nothing(monkeypatch) -> None:
    check = _mock(monkeypatch)
    rows = {"tts": _row("tts", "elevenlabs")}
    assert await check_voice_settings(rows, None, "voice-1") is None
    check.assert_not_awaited()


# --- the voice (provider asked) ---------------------------------------------


async def test_voice_that_cannot_speak_the_language_is_refused(monkeypatch) -> None:
    _mock(monkeypatch, cartesia=ValueError("no"), elevenlabs=_status_error(404))
    problem = await check_voice_settings({}, "fr", "voice-1")
    assert problem is not None
    assert problem.field == "voice_id"
    assert "French" in problem.message
    assert "cartesia" not in problem.message.lower()


async def test_voice_that_speaks_the_language_passes(monkeypatch) -> None:
    _mock(monkeypatch, cartesia=_status_error(404), elevenlabs=None)
    assert await check_voice_settings({}, "fr", "voice-1") is None


async def test_house_mode_asks_each_house_provider_for_the_language(
    monkeypatch,
) -> None:
    check = _mock(monkeypatch, cartesia=None, elevenlabs=None)
    await check_voice_settings({}, "fr", "voice-1")
    assert sorted(c.args[0] for c in check.await_args_list) == [
        "cartesia",
        "elevenlabs",
    ]
    # Thai has one house voice provider only.
    check.reset_mock()
    await check_voice_settings({}, "th", "voice-1")
    assert [c.args[0] for c in check.await_args_list] == ["cartesia"]


async def test_workspace_provider_is_the_only_one_asked(monkeypatch) -> None:
    check = _mock(monkeypatch, elevenlabs=ValueError("no"))
    rows = {"tts": _row("tts", "elevenlabs", model="eleven_turbo_v2_5")}
    problem = await check_voice_settings(rows, "fr", "voice-1")
    assert problem is not None and problem.field == "voice_id"
    check.assert_awaited_once_with(
        "elevenlabs", "voice-1", "eleven_turbo_v2_5", "house-e", "fr"
    )


async def test_workspace_provider_that_cannot_speak_it_with_fallback_asks_house(
    monkeypatch,
) -> None:
    check = _mock(monkeypatch, cartesia=None)
    rows = {"tts": _row("tts", "elevenlabs", fallback=True)}
    assert await check_voice_settings(rows, "th", "voice-1") is None
    assert [c.args[0] for c in check.await_args_list] == ["cartesia"]


@pytest.mark.parametrize(
    "failure",
    [
        _status_error(503),
        _status_error(429),
        _status_error(401),
        httpx.ConnectError("down"),
        json.JSONDecodeError("bad", "", 0),
        TimeoutError(),
    ],
)
async def test_provider_down_lets_it_through(monkeypatch, failure) -> None:
    _mock(monkeypatch, cartesia=ValueError("no"), elevenlabs=failure)
    assert await check_voice_settings({}, "fr", "voice-1") is None


async def test_voice_found_nowhere_lets_it_through(monkeypatch) -> None:
    _mock(monkeypatch, cartesia=_status_error(404), elevenlabs=_status_error(404))
    assert await check_voice_settings({}, "fr", "voice-1") is None


async def test_slow_provider_is_cut_off_and_lets_it_through(monkeypatch) -> None:
    monkeypatch.setattr(voice_check, "VOICE_CHECK_TIMEOUT_SECONDS", 0.01)

    async def slow(*_args):
        import asyncio

        await asyncio.sleep(1)

    monkeypatch.setattr(voice_check, "validate_voice_language", slow)
    assert await check_voice_settings({}, "fr", "voice-1") is None


async def test_no_house_key_asks_nothing(monkeypatch) -> None:
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    check = _mock(monkeypatch)
    assert await check_voice_settings({}, "fr", "voice-1") is None
    check.assert_not_awaited()


async def test_unknown_voice_model_asks_nothing(monkeypatch) -> None:
    check = _mock(monkeypatch, cartesia=ValueError("no"))
    rows = {"tts": _row("tts", "cartesia", model="unreviewed-model")}
    assert await check_voice_settings(rows, "fr", "voice-1") is None
    check.assert_not_awaited()


async def test_voice_id_that_no_provider_accepts_asks_nothing(monkeypatch) -> None:
    check = _mock(monkeypatch)
    assert await check_voice_settings({}, "fr", "not a voice id!") is None
    check.assert_not_awaited()
