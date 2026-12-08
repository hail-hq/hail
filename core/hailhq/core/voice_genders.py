"""The gender of each voice in Hail's catalog, and the backup voice that matches it.

When a call's voice fails, the call moves to a backup voice. The backup sounds
like the same speaker: the same gender, and a voice made for the call's
language where one exists.

Approved voices carry their gender in their own entry (approved_voices.py).
Preset voices (Gemini) take theirs from preset_voice_genders.json, which a
weekly job writes from the provider's voice list
(scripts/ops/sync_voice_genders.py). A voice in neither place has no known
gender: its call keeps the default order of backup voices.

The ELEVENLABS_VOICE_ID and CARTESIA_VOICE_ID settings are the default
voices: a backup uses one when it has the call's gender and Hail has no voice
of that gender made for the call's language, or when Hail has no approved
voice of that gender for the provider.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from hailhq.core import approved_voices as approved

__all__ = [
    "PRESET_BACKUP_VOICES",
    "PRESET_VOICE_GENDERS",
    "Gender",
    "backup_voice",
    "listed_voice_owner",
    "voice_gender",
]

log = logging.getLogger(__name__)

Gender = Literal["female", "male", "neutral"]

_GENDERS_FILE = Path(__file__).with_name("preset_voice_genders.json")


def _load_preset_genders(path: Path = _GENDERS_FILE) -> dict[str, dict[str, Gender]]:
    """{provider: {voice id in lower case: gender}} from the weekly file.

    Fails open: a missing or broken file gives no known genders, so backups
    keep their default order and the call still starts. A broken provider
    entry loses only that provider's genders.
    """
    try:
        providers = json.loads(path.read_text()).items()
    except Exception:
        log.warning("Preset voice genders could not load from %s", path, exc_info=True)
        return {}
    loaded: dict[str, dict[str, Gender]] = {}
    for provider, voices in providers:
        try:
            loaded[provider] = {
                str(voice).casefold(): gender
                for voice, gender in voices.items()
                if gender in ("female", "male", "neutral")
            }
        except Exception:
            log.warning(
                "Preset voice genders for %s could not load from %s",
                provider,
                path,
                exc_info=True,
            )
    return loaded


PRESET_VOICE_GENDERS: dict[str, dict[str, Gender]] = _load_preset_genders()

# The voices a preset provider backs up each gender with, best first. Hail
# picks these for the phone; the weekly file only says which gender a voice
# has. The second voice is for a call whose own voice is the first.
PRESET_BACKUP_VOICES: dict[str, dict[Gender, tuple[str, ...]]] = {
    "gemini": {"male": ("Charon", "Achird"), "female": ("Kore", "Achernar")},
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
        gender = genders.get(voice_id.casefold())
        if gender is not None:
            return gender
    return None


def listed_voice_owner(voice_id: str | None) -> str | None:
    """The preset provider whose weekly voice list has ``voice_id``. No network.

    For a voice saved without its provider: a Gemini name such as Kore
    belongs to Gemini, not to Cartesia or ElevenLabs.
    """
    if not isinstance(voice_id, str) or not voice_id:
        return None
    return next(
        (
            provider
            for provider, genders in PRESET_VOICE_GENDERS.items()
            if voice_id.casefold() in genders
        ),
        None,
    )


def backup_voice(
    provider: str,
    language: str | None,
    gender: Gender | None,
    default: str | None,
    *,
    exclude: str | None = None,
) -> str | None:
    """The voice ``provider`` backs up a ``gender`` voice with.

    The gender comes first, then the language. In order: ``default`` when it
    has that gender and is made for ``language``; a voice of that gender made
    for ``language``; ``default`` when it has that gender; a voice of that
    gender made for another language (each provider here speaks every
    language it is offered for); ``default``. ``exclude`` is the call's own
    voice, which is never returned: when nothing else is left, the answer is
    None. A voice with no known gender, or a neutral one, keeps ``default``.
    """
    excluded = (exclude or "").casefold()
    if (default or "").casefold() == excluded:
        default = None
    if gender not in ("female", "male"):
        return default
    own = approved.approved_voices(language)
    others = [
        voice
        for voices in approved.APPROVED_VOICES.values()
        if voices is not own
        for voice in voices
    ]

    def matching(voices: Iterable[approved.ApprovedVoice]) -> list[str]:
        return [
            voice.voice_id
            for voice in voices
            if voice.provider == provider and voice.gender == gender
        ]

    made_for_language = matching(own)
    same_gender_default = (
        [default] if default and voice_gender(provider, default) == gender else []
    )
    if same_gender_default and default in made_for_language:
        made_for_language.insert(0, default)
    candidates = [
        *made_for_language,
        *same_gender_default,
        *matching(others),
        *PRESET_BACKUP_VOICES.get(provider, {}).get(gender, ()),
    ]
    return next(
        (voice for voice in candidates if voice.casefold() != excluded), default
    )
