"""Every voice in Hail's catalog has a gender, and backups match it."""

from __future__ import annotations

import pytest
from hailhq.core.approved_voices import APPROVED_VOICES
from hailhq.core.config import Settings
from hailhq.core.provider_config import TTS_PRESET_MODELS
from hailhq.core.voice_genders import PRESET_VOICE_GENDERS, backup_voice, voice_gender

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
    for genders in PRESET_VOICE_GENDERS.values():
        names = [name.casefold() for name in genders]
        assert len(names) == len(set(names))
        # Each provider can back up a female and a male voice.
        assert {"female", "male"} <= set(genders.values())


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
