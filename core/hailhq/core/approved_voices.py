"""Hail's approved voices: the voices Hail offers on its own keys.

The owner listened to each one at phone quality and approved it. Each is one
of ElevenLabs' own Infinity voices, with a 4015-day notice period before
removal. Voices that a person recorded and shared are left out, so no voice is
named after a real person. ElevenLabs keeps the notice period only for
accounts that saved or used the voice, so every voice here is saved on Hail's
ElevenLabs account.

Charon (Gemini) is the default wherever Gemini speaks the language; these
voices follow it in the picker. Where a language has approved voices, the
picker offers only those after Charon, plus a Gemini voice when they lack a
gender (voice_catalog._missing_gender_choices). Other languages keep the automatic
picker (voice_catalog.shortlist). A new voice needs one entry here, with its
gender and reason. The gender picks the backup voice when a call's voice
fails (voice_genders.backup_voice).

ACCENTS lists the regional accents of a language (British English, Indian
English): each has its own entry in the console's language list and offers
only its own voices. They are Gemini voices made for that accent, on the same
model as Charon, so they stay as long as that model does. A call keeps the
language's code (``en``); the saved voice carries the accent. A new accent
needs one entry here: 3 to 6 of Gemini's agent voices whose ``language_code``
is that locale (or its ``gemini_locale``), both genders, spread over the
regional accents Gemini lists for it (Manchester, Glasgow). Each must read a
test line word for word at phone quality.
"""

from __future__ import annotations

from typing import Literal

from hailhq.core.languages import Language
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ACCENTS",
    "APPROVED_VOICES",
    "Accent",
    "ApprovedVoice",
    "approved_voice_ids",
    "approved_voices",
]


class ApprovedVoice(BaseModel):
    """One approved voice and why it was chosen."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["cartesia", "elevenlabs", "gemini"]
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


class Accent(BaseModel):
    """One regional accent of a language and the voices it offers."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    # BCP-47, as in Gemini's voice list: language, then region (en-GB).
    locale: str = Field(pattern=r"^[a-z]{2}-[A-Z]{2}$")
    name: str = Field(min_length=1, max_length=60)
    # Gemini's locale for these voices when it is not ``locale``: Gemini lists
    # Latin American Spanish as one es-419 locale, and its accent field
    # (Mexico Spanish, Argentina Spanish) tells the countries apart.
    gemini_locale: str | None = Field(default=None, pattern=r"^[a-z]{2}-[A-Z0-9]{2,3}$")
    voices: tuple[ApprovedVoice, ...] = Field(min_length=1)

    @property
    def language(self) -> str:
        return self.locale.split("-")[0]

    @property
    def region(self) -> str:
        return self.locale.split("-")[1]


def _gemini(
    voice_id: str, gender: Literal["female", "male"], reason: str
) -> ApprovedVoice:
    return ApprovedVoice(
        provider="gemini", voice_id=voice_id, gender=gender, reason=reason
    )


# In the order the language list shows them, each after its language.
# A voice's place in its accent sets its console name ("Voice 3"). Add new
# voices at the end and never reorder or remove one: that renames voices
# workspaces have saved. To change the default (the first voice), ask first.
ACCENTS: tuple[Accent, ...] = (
    Accent(
        locale="en-AU",
        name="English (Australia)",
        voices=(
            _gemini(
                "en-au-csagent-3",
                "female",
                "Female en-AU, Sydney English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-au-csagent-1",
                "male",
                "Male en-AU, Sydney English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-au-csagent-5",
                "female",
                "Female en-AU, Sydney English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-au-concierge-8",
                "male",
                "Male en-AU, Sydney English. Concierge & EA. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="en-CA",
        name="English (Canada)",
        voices=(
            _gemini(
                "en-ca-csagent-7",
                "female",
                "Female en-CA, Toronto English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-ca-csagent-3",
                "male",
                "Male en-CA, Vancouver English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-ca-csagent-4",
                "female",
                "Female en-CA, Toronto English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-ca-csagent-6",
                "male",
                "Male en-CA, Vancouver English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="en-IN",
        name="English (India)",
        voices=(
            _gemini(
                "en-in-csagent-5",
                "female",
                "Female en-IN, Indian English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-in-csagent-1",
                "male",
                "Male en-IN, Indian English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-in-csagent-8",
                "female",
                "Female en-IN, Indian English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-in-csagent-4",
                "male",
                "Male en-IN, Indian English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="en-IE",
        name="English (Ireland)",
        voices=(
            _gemini(
                "en-ie-csagent-3",
                "female",
                "Female en-IE, Dublin English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-ie-csagent-1",
                "male",
                "Male en-IE, Dublin English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-ie-csagent-2",
                "female",
                "Female en-IE, Dublin English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-ie-csagent-4",
                "male",
                "Male en-IE, Dublin English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="en-NZ",
        name="English (New Zealand)",
        voices=(
            _gemini(
                "en-nz-csagent-2",
                "female",
                "Female en-NZ, Auckland New Zealand English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-nz-csagent-4",
                "male",
                "Male en-NZ, Auckland New Zealand English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-nz-csagent-7",
                "female",
                "Female en-NZ, Auckland New Zealand English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-nz-csagent-6",
                "male",
                "Male en-NZ, Auckland New Zealand English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="en-ZA",
        name="English (South Africa)",
        voices=(
            _gemini(
                "en-za-csagent-2",
                "female",
                "Female en-ZA, Cape Town English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-za-csagent-1",
                "male",
                "Male en-ZA, Cape Town English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-za-csagent-3",
                "female",
                "Female en-ZA, Cape Town English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-za-csagent-4",
                "male",
                "Male en-ZA, Cape Town English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="en-GB",
        name="English (UK)",
        voices=(
            _gemini(
                "en-gb-csagent-10",
                "female",
                "Female en-GB, Winchester English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-gb-csagent-3",
                "male",
                "Male en-GB, Manchester English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-gb-concierge-11",
                "female",
                "Female en-GB, Bristol English. Concierge & EA. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-gb-concierge-8",
                "male",
                "Male en-GB, Glasgow English. Concierge & EA. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-gb-advisor-7",
                "female",
                "Female en-GB, Newcastle English. Authoritative Advisor. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "en-gb-csagent-5",
                "male",
                "Male en-GB, Liverpool English. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="fr-CA",
        name="French (Canada)",
        voices=(
            _gemini(
                "fr-ca-csagent-1",
                "female",
                "Female fr-CA, Montreal French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "fr-ca-csagent-2",
                "male",
                "Male fr-CA, Montreal French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "fr-ca-csagent-3",
                "female",
                "Female fr-CA, Montreal French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "fr-ca-csagent-5",
                "male",
                "Male fr-CA, Montreal French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="fr-FR",
        name="French (France)",
        voices=(
            _gemini(
                "fr-fr-csagent-1",
                "female",
                "Female fr-FR, Paris French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "fr-fr-csagent-2",
                "male",
                "Male fr-FR, Paris French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "fr-fr-csagent-11",
                "female",
                "Female fr-FR, Paris French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "fr-fr-csagent-4",
                "male",
                "Male fr-FR, Paris French. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="pt-BR",
        name="Portuguese (Brazil)",
        voices=(
            _gemini(
                "pt-br-csagent-1",
                "female",
                "Female pt-BR, Brazilian Portuguese. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "pt-br-csagent-10",
                "male",
                "Male pt-BR, Brazilian Portuguese. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "pt-br-csagent-11",
                "female",
                "Female pt-BR, Brazilian Portuguese. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "pt-br-csagent-2",
                "male",
                "Male pt-BR, Brazilian Portuguese. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="pt-PT",
        name="Portuguese (Portugal)",
        voices=(
            _gemini(
                "pt-pt-csagent-1",
                "female",
                "Female pt-PT, Peninsular Portuguese. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "pt-pt-assistant-2",
                "male",
                "Male pt-PT, Peninsular Portuguese. Digital Assistant. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "pt-pt-csagent-2",
                "female",
                "Female pt-PT, Peninsular Portuguese. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "pt-pt-assistant-3",
                "male",
                "Male pt-PT, Peninsular Portuguese. Digital Assistant. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="es-AR",
        name="Spanish (Argentina)",
        gemini_locale="es-419",
        voices=(
            _gemini(
                "es-419-csagent-1",
                "female",
                "Female es-419, Argentina Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-419-csagent-10",
                "male",
                "Male es-419, Argentina Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-419-csagent-12",
                "female",
                "Female es-419, Argentina Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-419-csagent-11",
                "male",
                "Male es-419, Argentina Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="es-MX",
        name="Spanish (Mexico)",
        gemini_locale="es-419",
        voices=(
            _gemini(
                "es-419-csagent-7",
                "female",
                "Female es-419, Mexico Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-419-csagent-4",
                "male",
                "Male es-419, Mexico Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-419-concierge-5",
                "female",
                "Female es-419, Mexico Spanish. Concierge. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-419-csagent-9",
                "male",
                "Male es-419, Mexico Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
        ),
    ),
    Accent(
        locale="es-ES",
        name="Spanish (Spain)",
        voices=(
            _gemini(
                "es-es-csagent-5",
                "female",
                "Female es-ES, Castilian Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-es-csagent-3",
                "male",
                "Male es-ES, Castilian Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-es-csagent-6",
                "female",
                "Female es-ES, Castilian Spanish. Call Center Agent. Read a test line word for word at phone quality.",
            ),
            _gemini(
                "es-es-concierge-12",
                "male",
                "Male es-ES, Castilian Spanish. Concierge. Read a test line word for word at phone quality.",
            ),
        ),
    ),
)
