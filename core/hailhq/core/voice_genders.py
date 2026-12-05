"""The gender of each voice in Hail's catalog, and the backup voice that matches it.

When a call's voice fails, the call moves to a backup voice. The backup sounds
like the same speaker: the same gender, and a voice made for the call's
language where one exists.

Approved voices carry their gender in their own entry (approved_voices.py).
Gemini voices are listed below, with the gender Google's voice list gives
(GET /v1beta/voices on the Gemini API). A voice in neither place has no known
gender: its call keeps the default order of backup voices. A new voice needs
one entry, no new code.
"""

from __future__ import annotations

from typing import Literal

from hailhq.core import approved_voices as approved

__all__ = ["PRESET_VOICE_GENDERS", "Gender", "backup_voice", "voice_gender"]

Gender = Literal["female", "male", "neutral"]

# Voices of the preset speech providers, by provider. Names match in any case.
# The first voice of each gender is that provider's backup for a voice of
# that gender, so the most natural phone voices come first.
PRESET_VOICE_GENDERS: dict[str, dict[str, Gender]] = {
    "gemini": {
        "Charon": "male",
        "Kore": "female",
        "Achernar": "female",
        "Achird": "male",
        "Algenib": "male",
        "Algieba": "male",
        "Alnilam": "male",
        "Aoede": "female",
        "Autonoe": "female",
        "Callirrhoe": "female",
        "Despina": "female",
        "Enceladus": "male",
        "Erinome": "female",
        "Fenrir": "male",
        "Gacrux": "female",
        "Iapetus": "male",
        "Laomedeia": "female",
        "Leda": "female",
        "Orus": "male",
        "Puck": "male",
        "Pulcherrima": "neutral",
        "Rasalgethi": "male",
        "Sadachbia": "male",
        "Sadaltager": "male",
        "Schedar": "male",
        "Sulafat": "female",
        "Umbriel": "male",
        "Vindemiatrix": "female",
        "Zephyr": "female",
        "Zubenelgenubi": "male",
    },
}


def voice_gender(provider: str | None, voice_id: str | None) -> Gender | None:
    """The gender of a voice, or None when Hail does not know it.

    ``provider`` None looks the voice up with every provider.
    """
    if not voice_id:
        return None
    for voices in approved.APPROVED_VOICES.values():
        for voice in voices:
            if voice.voice_id == voice_id and provider in (None, voice.provider):
                return voice.gender
    for owner, genders in PRESET_VOICE_GENDERS.items():
        if provider not in (None, owner):
            continue
        for name, gender in genders.items():
            if name.casefold() == voice_id.casefold():
                return gender
    return None


def backup_voice(
    provider: str,
    language: str | None,
    gender: Gender | None,
    default: str | None,
    *,
    exclude: str | None = None,
) -> str | None:
    """The voice ``provider`` backs up a ``gender`` voice with.

    In order: ``default`` when it has that gender; a voice of that gender made
    for ``language``; a voice of that gender made for another language (each
    provider here speaks every language it is offered for); ``default``.
    ``exclude`` is the call's own voice, which is not its own backup. A voice
    with no known gender, or a neutral one, keeps ``default``.
    """
    if gender not in ("female", "male"):
        return default
    excluded = (exclude or "").casefold()
    if (default or "").casefold() != excluded and (
        voice_gender(provider, default) == gender
    ):
        return default
    own = approved.approved_voices(language)
    others = [
        voice
        for voices in approved.APPROVED_VOICES.values()
        if voices is not own
        for voice in voices
    ]
    candidates = [
        voice.voice_id
        for voice in (*own, *others)
        if voice.provider == provider and voice.gender == gender
    ]
    candidates += [
        name
        for name, voice_gender_ in PRESET_VOICE_GENDERS.get(provider, {}).items()
        if voice_gender_ == gender
    ]
    return next(
        (voice for voice in candidates if voice.casefold() != excluded), default
    )
