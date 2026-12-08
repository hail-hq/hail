"""Every voice in Hail's catalog has a gender, and backups match it."""

from __future__ import annotations

import pytest
from hailhq.core import voice_genders
from hailhq.core.approved_voices import APPROVED_VOICES
from hailhq.core.config import Settings
from hailhq.core.provider_config import TTS_PRESET_MODELS
from hailhq.core.voice_genders import (
    PRESET_BACKUP_VOICES,
    PRESET_VOICE_GENDERS,
    backup_voice,
    voice_gender,
)

_ALL_APPROVED = [voice for voices in APPROVED_VOICES.values() for voice in voices]


@pytest.mark.parametrize("voice", _ALL_APPROVED, ids=lambda v: v.voice_id)
def test_every_approved_voice_has_the_gender_its_reason_names(voice):
    assert voice.gender in ("female", "male")
    assert f", {voice.gender} " in voice.reason
    assert voice_gender(voice.provider, voice.voice_id) == voice.gender


def test_hails_default_gemini_voice_has_a_gender():
    default = Settings.model_fields["gemini_voice_id"].default
    assert voice_gender("gemini", default) == "male"


def test_preset_genders_are_only_for_preset_providers():
    assert set(PRESET_VOICE_GENDERS) <= set(TTS_PRESET_MODELS)
    assert set(PRESET_BACKUP_VOICES) <= set(TTS_PRESET_MODELS)


def test_the_weekly_genders_file_loads():
    # The weekly sync writes it; a call without it would have no known gender.
    assert len(PRESET_VOICE_GENDERS["gemini"]) > 30
    for genders in PRESET_VOICE_GENDERS.values():
        assert {"female", "male"} <= set(genders.values())


@pytest.mark.parametrize(
    ("provider", "gender", "voice"),
    [
        (provider, gender, voice)
        for provider, picks in PRESET_BACKUP_VOICES.items()
        for gender, voices in picks.items()
        for voice in voices
    ],
)
def test_each_backup_pick_has_its_gender_in_the_weekly_file(provider, gender, voice):
    # A sync that drops or relabels a pick fails here, not on a call.
    assert voice_gender(provider, voice) == gender


def test_each_provider_backs_up_both_genders_with_a_set_voice():
    assert backup_voice("gemini", "en", "male", None) == (
        PRESET_BACKUP_VOICES["gemini"]["male"][0]
    )
    assert backup_voice("gemini", "en", "female", None) == (
        PRESET_BACKUP_VOICES["gemini"]["female"][0]
    )


def test_a_missing_or_broken_genders_file_fails_open(tmp_path):
    assert voice_genders._load_preset_genders(tmp_path / "missing.json") == {}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert voice_genders._load_preset_genders(broken) == {}


def test_one_broken_provider_keeps_the_other_providers_genders(tmp_path):
    path = tmp_path / "genders.json"
    path.write_text('{"gemini": {"Kore": "female"}, "other": ["not", "a", "map"]}')
    assert voice_genders._load_preset_genders(path) == {"gemini": {"kore": "female"}}


def test_a_listed_voice_names_its_provider():
    assert voice_genders.listed_voice_owner("kore") == "gemini"
    assert voice_genders.listed_voice_owner(_ALL_APPROVED[0].voice_id) is None
    assert voice_genders.listed_voice_owner(None) is None


def test_gemini_names_match_in_any_case():
    assert voice_gender("gemini", "kore") == "female"
    assert voice_gender(None, "CHARON") == "male"
    assert voice_gender("elevenlabs", "Charon") is None


def test_an_unknown_voice_has_no_gender():
    assert voice_gender(None, "not-a-catalog-voice") is None
    assert voice_gender("gemini", None) is None


@pytest.mark.parametrize("language", [None, *APPROVED_VOICES])
@pytest.mark.parametrize("gender", ["female", "male"])
@pytest.mark.parametrize("provider", ["elevenlabs", "gemini"])
def test_the_backup_has_the_gender_of_the_calls_voice(provider, language, gender):
    voice = backup_voice(provider, language, gender, "unknown-default")
    assert voice_gender(provider, voice) == gender


def test_the_backup_prefers_a_voice_made_for_the_language():
    male_en = backup_voice("elevenlabs", "en", "male", None)
    assert male_en in {v.voice_id for v in APPROVED_VOICES["en"] if v.gender == "male"}
    for language, voices in APPROVED_VOICES.items():
        for gender in ("female", "male"):
            made_for_it = [v.voice_id for v in voices if v.gender == gender]
            if made_for_it:
                assert backup_voice("elevenlabs", language, gender, None) == (
                    made_for_it[0]
                )


def test_a_default_voice_of_the_right_gender_stays():
    assert backup_voice("gemini", "en", "female", "Aoede") == "Aoede"
    # The call's own voice is not its own backup.
    assert backup_voice("gemini", "en", "female", "Kore", exclude="Kore") != "Kore"


@pytest.mark.parametrize("gender", [None, "neutral"])
def test_a_voice_of_unknown_or_neutral_gender_keeps_the_default(gender):
    assert backup_voice("elevenlabs", "en", gender, "house-default") == "house-default"


def test_a_provider_with_no_voice_of_that_gender_keeps_the_default():
    assert backup_voice("cartesia", "en", "male", "house-default") == "house-default"


def test_the_calls_own_voice_is_not_its_backup_in_any_case():
    assert backup_voice("gemini", "en", "male", "Charon", exclude="charon") != (
        "Charon"
    )


def _approved(language: str, gender: str) -> str:
    return next(v.voice_id for v in APPROVED_VOICES[language] if v.gender == gender)


def test_a_voice_made_for_the_language_beats_a_default_of_another_language():
    # A Spanish call on a male voice, with an English male default: the
    # backup stays male and speaks Spanish as its own language.
    default = _approved("en", "male")
    assert backup_voice("elevenlabs", "es", "male", default) == _approved("es", "male")


def test_a_default_made_for_the_language_stays_first():
    female_en = [v.voice_id for v in APPROVED_VOICES["en"] if v.gender == "female"]
    default = female_en[-1]
    assert default != female_en[0]
    assert backup_voice("elevenlabs", "en", "female", default) == default
    # The call's own voice is still not its own backup.
    assert backup_voice("elevenlabs", "en", "female", default, exclude=default) == (
        female_en[0]
    )


def test_a_default_of_the_gender_beats_a_voice_made_for_another_language():
    # German has no male approved voice: the male default comes before the
    # male voices made for other languages.
    assert not [v for v in APPROVED_VOICES["de"] if v.gender == "male"]
    default = _approved("es", "male")
    assert backup_voice("elevenlabs", "de", "male", default) == default


@pytest.mark.parametrize("gender", [None, "neutral", "female", "male"])
def test_the_calls_own_voice_is_never_its_backup(gender):
    # Cartesia has no approved voice: only the default is left, and it is
    # the call's own voice.
    assert (
        backup_voice("cartesia", "en", gender, "own-voice", exclude="OWN-VOICE") is None
    )
    assert backup_voice("cartesia", "en", gender, "own-voice", exclude="other") == (
        "own-voice"
    )
