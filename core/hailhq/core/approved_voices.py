"""Hail's approved voices: the voices Hail offers on its own keys.

The owner listened to each one at phone quality and approved it. Each is one
of ElevenLabs' own Infinity voices, with a 4015-day notice period before
removal. Voices that a person recorded and shared are left out, so no voice is
named after a real person. ElevenLabs keeps the notice period only for
accounts that saved or used the voice, so every voice here is saved on Hail's
ElevenLabs account.

Charon (Gemini) is the default wherever Gemini speaks the language; these
voices follow it in the picker. Where a language has approved voices, the
picker offers only those after Charon. Other languages keep the automatic
picker (voice_catalog.shortlist). A new voice needs one entry here, with its
gender and reason. The gender picks the backup voice when a call's voice
fails (voice_genders.backup_voice).
"""

from __future__ import annotations

from typing import Literal

from hailhq.core.languages import Language
from pydantic import BaseModel, ConfigDict, Field

__all__ = ["APPROVED_VOICES", "ApprovedVoice", "approved_voice_ids", "approved_voices"]


class ApprovedVoice(BaseModel):
    """One approved voice and why it was chosen."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["cartesia", "elevenlabs"]
    voice_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    gender: Literal["female", "male"]
    reason: str = Field(min_length=1, max_length=500)


def _voice(
    voice_id: str, gender: Literal["female", "male"], reason: str
) -> ApprovedVoice:
    return ApprovedVoice(
        provider="elevenlabs", voice_id=voice_id, gender=gender, reason=reason
    )


APPROVED_VOICES: dict[Language, tuple[ApprovedVoice, ...]] = {
    "en": (
        _voice(
            "imUL0PI6vneM0Ei5YNAz",
            "female",
            "Kira, female en-US. Made for customer support, puts callers at ease. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "E5vwBa1swCEXshQFkLEu",
            "male",
            "Derek, male en-US. Clear neutral accent, steady and patient. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "aMSt68OGf4xUZAnLpTU8",
            "female",
            "Juniper, female en-US. Grounded and professional, tagged for conversational AI. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "es": (
        _voice(
            "IhY4M972n9BRInNffBsN",
            "male",
            "Cristobal, male es-CL. Made for conversational AI agents and customer service. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "TZvhlMgMw2P4gPSuD8v7",
            "female",
            "Agustina, female es-AR. Calm and reassuring, made for customer service agents. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "de": (
        _voice(
            "QXHnki3JKYlV5gTqZISB",
            "female",
            "Merle, female de-DE. Friendly and natural, made for conversational AI. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "pt": (
        _voice(
            "322VdFt6zYad9Dz0O6rl",
            "female",
            "Ines, female pt-PT. Grounded and professional, made for virtual assistants. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "hi": (
        _voice(
            "pK6d9s3qOoKanWljVcOX",
            "female",
            "Priya, female hi-IN. Steady and professional. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "zh": (
        _voice(
            "007rapvffUWW4JvRagws",
            "male",
            "Bo, male Mandarin cmn-CN. Calm and steady. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "ar": (
        _voice(
            "RL04FaPrUG6vS8aWd9NZ",
            "male",
            "Faris, male ar-LB. Puts listeners at ease, made for customer service. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "iIIMrkfGuAyFOZsShpgf",
            "female",
            "Haneen, female ar-LB. Clear and calm. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
}


def approved_voices(language: str | None) -> tuple[ApprovedVoice, ...]:
    """The approved voices for ``language``, in the order the picker shows them."""
    return APPROVED_VOICES.get(language or "en", ())  # type: ignore[arg-type]


def approved_voice_ids(provider: str) -> frozenset[str]:
    """Every approved voice of ``provider``, in any language."""
    return frozenset(
        voice.voice_id
        for voices in APPROVED_VOICES.values()
        for voice in voices
        if voice.provider == provider
    )
