"""Regional accents: the table's rules and the voices the picker offers."""

from unittest.mock import AsyncMock

import pytest
from hailhq.core import voice_catalog as catalog
from hailhq.core.approved_voices import ACCENTS
from hailhq.core.config import settings
from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.core.provider_config import TTS_PRESET_MODELS
from hailhq.core.voice_genders import PRESET_VOICE_GENDERS, voice_gender


@pytest.mark.parametrize("accent", ACCENTS, ids=lambda a: a.locale)
def test_each_accent_offers_three_to_six_gemini_voices_of_both_genders(accent):
    assert accent.language in SUPPORTED_LANGUAGES
    assert "gemini" in SUPPORTED_LANGUAGES[accent.language].tts
    assert 3 <= len(accent.voices) <= 6
    assert {v.gender for v in accent.voices} == {"female", "male"}
    for voice in accent.voices:
        assert voice.provider == "gemini"
        # Gemini names each regional voice after its locale (en-gb-...).
        assert voice.voice_id.startswith(
            (accent.gemini_locale or accent.locale).lower() + "-"
        )
        # The weekly voice list still has it, with the same gender: a voice
        # Gemini drops or changes fails here.
        assert PRESET_VOICE_GENDERS["gemini"][voice.voice_id] == voice.gender
        assert voice_gender("gemini", voice.voice_id) == voice.gender


def test_accents_are_unique_and_each_voice_belongs_to_one():
    assert len({a.locale for a in ACCENTS}) == len(ACCENTS)
    assert len({a.name for a in ACCENTS}) == len(ACCENTS)
    ids = [v.voice_id for a in ACCENTS for v in a.voices]
    assert len(set(ids)) == len(ids)


def test_language_list_names_each_accent_and_its_voices(monkeypatch):
    monkeypatch.setattr(catalog, "tts_preset_configured", lambda provider: True)
    options = {o["code"]: o for o in catalog.language_options()}
    english = options["en"]["accents"]
    assert [a["locale"] for a in english] == [
        a.locale for a in ACCENTS if a.language == "en"
    ]
    uk = next(a for a in english if a["code"] == "GB")
    assert uk["name"] == "English (UK)"
    assert uk["voice_ids"][0] == "en-gb-csagent-10"
    assert options["de"]["accents"] == []


def test_language_list_has_no_accent_where_gemini_cannot_speak(monkeypatch):
    monkeypatch.setattr(catalog, "tts_preset_configured", lambda provider: False)
    assert all(o["accents"] == [] for o in catalog.language_options())


@pytest.fixture()
def gemini_speaks(monkeypatch):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(
        catalog, "preset_credentials_available", AsyncMock(return_value=True)
    )
    rows = [
        {
            "id": "en-gb-csagent-10",
            "name": "Customer Support Agent 10",
            "gender": "female",
            "locale": "en-GB",
            "accent": "Winchester English",
        }
    ]
    monkeypatch.setattr(catalog, "preset_voices", AsyncMock(return_value=rows))


async def test_an_accent_offers_only_its_voices_first_one_default(gemini_speaks):
    result = await catalog.voice_catalogue("en", include_direct=True, accent="GB")
    assert result["default_voice"] == {"provider": "gemini", "id": "en-gb-csagent-10"}
    assert result["partial"] is False
    first = result["voices"][0]
    # Never the provider's own name, which would name the provider.
    assert first["name"] == "Voice 1"
    assert first["description"] == "Winchester English"
    assert first["accent"] == {"label": "Winchester English", "country_code": "GB"}
    assert first["model"] == TTS_PRESET_MODELS["gemini"]
    assert first["multilingual"] is False
    # Gemini's loaded list has only the first voice: the others are left out.
    assert len(result["voices"]) == 1


async def test_an_accent_offers_its_whole_table_when_the_list_is_empty(
    gemini_speaks, monkeypatch
):
    monkeypatch.setattr(catalog, "preset_voices", AsyncMock(return_value=[]))
    uk = next(a for a in ACCENTS if a.locale == "en-GB")
    result = await catalog.voice_catalogue("en", include_direct=True, accent="GB")
    assert [v["id"] for v in result["voices"]] == [v.voice_id for v in uk.voices]
    # Numbered in table order, labelled with the accent, while the list cannot load.
    assert [v["name"] for v in result["voices"]] == [
        f"Voice {n}" for n in range(1, len(uk.voices) + 1)
    ]
    assert {v["accent"]["label"] for v in result["voices"]} == {"English (UK)"}


async def test_an_accent_without_gemini_asks_for_a_retry(monkeypatch):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(
        catalog, "preset_credentials_available", AsyncMock(return_value=False)
    )
    result = await catalog.voice_catalogue("en", include_direct=True, accent="GB")
    assert result["voices"] == []
    assert result["default_voice"] is None
    assert result["partial"] is True


async def test_an_unknown_accent_is_refused():
    with pytest.raises(ValueError, match="accent"):
        await catalog.voice_catalogue("en", accent="XX")
    with pytest.raises(ValueError, match="accent"):
        await catalog.voice_catalogue("fr", accent="GB")


async def test_a_voice_keeps_its_number_when_another_is_gone(
    gemini_speaks, monkeypatch
):
    uk = next(a for a in ACCENTS if a.locale == "en-GB")
    third = uk.voices[2]
    rows = [{"id": third.voice_id, "name": "Provider Name 3", "accent": "x"}]
    monkeypatch.setattr(catalog, "preset_voices", AsyncMock(return_value=rows))
    result = await catalog.voice_catalogue("en", include_direct=True, accent="GB")
    assert [(v["id"], v["name"]) for v in result["voices"]] == [
        (third.voice_id, "Voice 3")
    ]
