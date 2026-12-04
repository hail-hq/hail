"""Hail's approved voices: the voices Hail offers on its own keys.

The owner listened to each one at phone quality and approved it. Each is an
ElevenLabs voice with a stated notice period before removal: 4015 days for
ElevenLabs' own Infinity voices, 730 days for library voices. ElevenLabs keeps
that promise only for accounts that saved or used the voice, so every voice
here is saved on Hail's ElevenLabs account.

Where a language has approved voices, the picker offers only those. Other
languages keep the automatic picker (voice_catalog.shortlist). A new voice
needs one entry here, with its reason.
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
    reason: str = Field(min_length=1, max_length=500)


def _voice(voice_id: str, reason: str) -> ApprovedVoice:
    return ApprovedVoice(provider="elevenlabs", voice_id=voice_id, reason=reason)


APPROVED_VOICES: dict[Language, tuple[ApprovedVoice, ...]] = {
    "en": (
        _voice(
            "imUL0PI6vneM0Ei5YNAz",
            "Kira, female en-US. Made for customer support, puts callers at ease. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "E5vwBa1swCEXshQFkLEu",
            "Derek, male en-US. Clear neutral accent, steady and patient. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "aMSt68OGf4xUZAnLpTU8",
            "Juniper, female en-US. Grounded and professional, tagged for conversational AI. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "es": (
        _voice(
            "9Godp7dNohUvXk6qp0gS",
            "Regina, female es-MX. Made for contact centers and phone support. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "IhY4M972n9BRInNffBsN",
            "Cristobal, male es-CL. Made for conversational AI agents and customer service. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "TZvhlMgMw2P4gPSuD8v7",
            "Agustina, female es-AR. Calm and reassuring, made for customer service agents. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "fr": (
        _voice(
            "YxrwjAKoUKULGd0g8K9Y",
            "Lucie, female fr-FR. Recorded by a customer care representative. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "eOwAMwUJEGkP44SKOXIH",
            "Julien, male fr-FR. Calm and clear, made for support and phone menus. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "HuLbOdhRlvQQN8oPP0AJ",
            "Claire, female fr-FR. Calm and professional customer service voice. Third-party voice, notice_period 730 days.",
        ),
    ),
    "de": (
        _voice(
            "QXHnki3JKYlV5gTqZISB",
            "Merle, female de-DE. Friendly and natural, made for conversational AI. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "fzqS9sNPYJhLlhsfDm0l",
            "Mark, male de-DE. Made for AI voice agents and call centers. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "zKHQdbB8oaQ7roNTiDTK",
            "Laura, female de-DE. Made for hotline assistants. Third-party voice, notice_period 730 days.",
        ),
    ),
    "pt": (
        _voice(
            "7iqXtOF3wl3pomwXFY7G",
            "Fernanda, female pt-BR. Made for phone menu and voice agents. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "czvzJwIVS2asEKnthV40",
            "Daniel, male pt-BR. Clear and welcoming conversational voice. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "322VdFt6zYad9Dz0O6rl",
            "Ines, female pt-PT. Grounded and professional, made for virtual assistants. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "it": (
        _voice(
            "8KInRSd4DtD5L5gK7itu",
            "Giusy, female it-IT. Made for sales and customer support. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "o4b57JYAECRMJyCEXyIE",
            "Brando, male it-IT. Calm customer care voice. Third-party voice, notice_period 730 days.",
        ),
    ),
    "nl": (
        _voice(
            "tvFp0BgJPrEXGoDhDIA4",
            "Thomas, male nl-NL. Made for customer service, support calls and reminders. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "5sOQIpQbG4XwqbEbuGNB",
            "Joyce, female nl-NL. Calm and reassuring customer service voice. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "fzC7H9Y1bPn3gzVLtghe",
            "Marceles, male nl-NL. Natural and clear conversational voice. Third-party voice, notice_period 730 days.",
        ),
    ),
    "hi": (
        _voice(
            "KYiVPerWcenyBTIvWbfY",
            "Sia, female hi-IN. Made for customer support and phone menus. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "WuePGPKIAIKI8COZpzce",
            "Amit Gupta, male hi-IN. Made for customer support and phone menus. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "pK6d9s3qOoKanWljVcOX",
            "Priya, female hi-IN. Steady and professional. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "ja": (
        _voice(
            "qbfQuoRJv1T3ei3qV4bc",
            "Kazuha, female ja-JP. Made for AI assistants, voice agents and support. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "GKDaBI8TKSBJVhsCLD6n",
            "Asahi, male ja-JP. Calm, made for conversations. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "G3EZ8O36A0x9lmeOtr0f",
            "Kaori, female ja-JP. Clear, friendly and conversational. Third-party voice, notice_period 730 days.",
        ),
    ),
    "zh": (
        _voice(
            "UFDAUkGzdLAEJlINT3Fx",
            "Lin, male Mandarin cmn-CN. Made for real-time conversational AI and support. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "R5E9sH7cGUEbuu7YE7K7",
            "Lucky Chan, male Mandarin. Made for customer care, phone menus and support calls. Third-party voice, notice_period 730 days.",
        ),
        _voice(
            "007rapvffUWW4JvRagws",
            "Bo, male Mandarin cmn-CN. Calm and steady. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
    ),
    "ar": (
        _voice(
            "RL04FaPrUG6vS8aWd9NZ",
            "Faris, male ar-LB. Puts listeners at ease, made for customer service. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "iIIMrkfGuAyFOZsShpgf",
            "Haneen, female ar-LB. Clear and calm. ElevenLabs Infinity voice, notice_period 4015 days.",
        ),
        _voice(
            "gVzwmdZzRgBrNjXaTmi5",
            "Layan, female ar-SA. Professional and steady. Owned by ElevenLabs, notice_period 730 days.",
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
