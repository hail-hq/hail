"""Checks for a voice and a language, before a call or an agent save.

Used by agent create and update (``POST /v1/agents``, ``PATCH
/v1/agents/{id}``) and by ``POST /v1/calls``. They refuse only what fails on
a call:

1. ``language_problem`` (no network): the workspace's active STT or TTS row
   cannot serve the language and its fallback is off. Same rule the voicebot
   applies when it builds the call (``pipeline.build_tts``,
   ``build_session``).
2. ``own_voice_problem`` (asks the provider): the workspace's own Cartesia or
   ElevenLabs key would speak the call, and its model cannot speak the
   language, or the voice is neither at that provider nor one of Hail's
   voices. Hail's own voices are checked by
   ``voice_catalog.with_voice_provider``, which refuses a voice Hail does not
   offer unless the workspace has its own key; this covers that own key.

Every voice speaks every language its model supports (Cartesia: "Every voice
can speak every language the model supports"; ElevenLabs keeps a voice's
character across its model's languages), so a voice is never refused for its
language. A provider that does not answer, or takes longer than
``VOICE_CHECK_TIMEOUT_SECONDS``, lets the request through (fail open), with a
warning in the log.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Literal

from cryptography.fernet import InvalidToken
from hailhq.core.config import settings
from hailhq.core.languages import (
    CARTESIA_MODEL_LANGUAGES,
    SUPPORTED_LANGUAGES,
    tts_providers_for,
)
from hailhq.core.models import OrgProviderConfig
from hailhq.core.provider_config import provider_cipher
from hailhq.core.schemas import VoiceConfig
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.voice_catalog import (
    elevenlabs_model_languages,
    is_hail_voice,
    voice_found,
)

__all__ = ["VoiceProblem", "language_problem", "own_voice_problem"]

logger = logging.getLogger(__name__)

# A call or a save waits at most this long for the provider. Longer: let it
# through.
VOICE_CHECK_TIMEOUT_SECONDS = 5.0

# Providers whose voices and models the check can look up with a key.
_LOOKUP_PROVIDERS = ("cartesia", "elevenlabs")


@dataclasses.dataclass(frozen=True)
class VoiceProblem:
    """Why the voice settings cannot work. ``field`` is the voice_config key."""

    field: Literal["language", "voice_id"]
    message: str


@dataclasses.dataclass(frozen=True)
class _OwnSpeaker:
    """The workspace's own key and model that would speak the call."""

    provider: str
    key: str
    model: str


def language_problem(
    rows: dict[str, OrgProviderConfig], language: str | None
) -> VoiceProblem | None:
    """The workspace's speech providers cannot serve ``language``.

    ``rows`` are the active provider rows by layer
    (``load_org_provider_configs``). A row whose fallback is on consents to
    Hail's providers taking over, so it is never refused.
    """
    if language is None or language not in SUPPORTED_LANGUAGES:
        return None
    caps = SUPPORTED_LANGUAGES[language]
    stt, tts = rows.get("stt"), rows.get("tts")
    if stt is not None and stt.provider not in caps.stt and not stt.fallback_enabled:
        return VoiceProblem(
            "language",
            f"Your workspace's speech recognition provider cannot understand "
            f"{caps.name}. Pick another language, or turn on fallback for "
            "that provider in Call settings, Advanced.",
        )
    if tts is not None and tts.provider not in caps.tts and not tts.fallback_enabled:
        return VoiceProblem(
            "language",
            f"Your workspace's voice provider cannot speak {caps.name}. Pick "
            "another language, or turn on fallback for that provider in Call "
            "settings, Advanced.",
        )
    return None


def _own_speaker(
    language: str | None, tts: OrgProviderConfig | None
) -> _OwnSpeaker | None:
    """The workspace's own Cartesia or ElevenLabs key that speaks the call,
    as ``pipeline.build_tts`` uses it. A row without its own key is a choice
    among Hail's voices, and a provider that cannot speak the language hands
    the call to Hail's (fallback on): neither is the workspace's speaker."""
    if (
        tts is None
        or tts.encrypted_api_key is None
        or tts.provider not in _LOOKUP_PROVIDERS
        or tts.provider not in tts_providers_for(language)
    ):
        return None
    try:
        key = provider_cipher().decrypt(tts.encrypted_api_key)
    except (InvalidToken, SecretKeyMissing):
        logger.warning("voice check: workspace voice key unreadable")
        return None
    default_model = (
        settings.cartesia_model
        if tts.provider == "cartesia"
        else settings.elevenlabs_model
    )
    model = (tts.params or {}).get("model") or default_model
    return _OwnSpeaker(tts.provider, key, model) if key and model else None


async def _model_speaks(speaker: _OwnSpeaker, language: str) -> bool | None:
    """Whether the speaker's model speaks ``language``; None: unknown."""
    if speaker.provider == "cartesia":
        allowed = settings.cartesia_model_languages.get(
            speaker.model, CARTESIA_MODEL_LANGUAGES.get(speaker.model)
        )
        return None if allowed is None else language in allowed
    try:
        languages = await elevenlabs_model_languages(speaker.model, speaker.key)
    except Exception:  # fail open on any provider fault
        logger.warning("voice check: voice model list did not answer")
        return None
    return None if languages is None else language in languages


async def _has_voice(speaker: _OwnSpeaker, voice_id: str) -> bool | None:
    """Whether the speaker has the voice; None: no answer."""
    try:
        return await voice_found(speaker.provider, voice_id, speaker.key)
    except Exception:  # fail open on any provider fault
        logger.warning("voice check: %s did not answer", speaker.provider)
        return None


async def _hail_offers(voice: VoiceConfig, language: str | None) -> bool | None:
    """Whether Hail offers the voice; None: unknown."""
    try:
        return await is_hail_voice(
            voice.voice_provider, voice.voice_id or "", language or "en"
        )
    except Exception:  # fail open on any lookup fault
        logger.warning("voice check: Hail's voice lists did not answer")
        return None


def _model_problem(language: str) -> VoiceProblem:
    return VoiceProblem(
        "language",
        f"Your workspace's voice model cannot speak "
        f"{SUPPORTED_LANGUAGES[language].name}. Pick another language, or "
        "change the model in Call settings, Advanced.",
    )


def _not_found() -> VoiceProblem:
    return VoiceProblem("voice_id", "We could not find this voice. Pick another voice.")


async def _ask_own_provider(
    tts: OrgProviderConfig, own: _OwnSpeaker, voice: VoiceConfig
) -> VoiceProblem | None:
    language = voice.language
    # No language: the call speaks the providers' default (English), so only
    # the voice is looked up.
    speaks = await _model_speaks(own, language) if language is not None else None
    if speaks is False and not tts.fallback_enabled:
        return _model_problem(language)
    if not voice.voice_id or voice.voice_provider not in (None, own.provider):
        # Another provider's voice goes to Hail's voices, which
        # with_voice_provider checks.
        return None
    found = await _has_voice(own, voice.voice_id)
    if found is None or (found and speaks is not False):
        return None
    # The workspace's own key cannot speak this voice in this language. A
    # voice Hail offers is not refused: with fallback on Hail's voices speak
    # the call, and a provider may not list a shared voice its key can speak.
    if await _hail_offers(voice, language) is not False:
        return None
    if found and language is not None:
        return _model_problem(language)
    return _not_found()


async def own_voice_problem(
    rows: dict[str, OrgProviderConfig], voice: VoiceConfig
) -> VoiceProblem | None:
    """The workspace's own voice key cannot speak ``voice`` (step 2).

    ``voice`` is the saved or sent voice config, with its ``voice_provider``
    already found (``with_voice_provider``) and the language the call will
    speak. Waits at most ``VOICE_CHECK_TIMEOUT_SECONDS``.
    """
    if voice.language is not None and voice.language not in SUPPORTED_LANGUAGES:
        return None
    tts = rows.get("tts")
    own = _own_speaker(voice.language, tts)
    if own is None or tts is None:
        return None
    try:
        return await asyncio.wait_for(
            _ask_own_provider(tts, own, voice), VOICE_CHECK_TIMEOUT_SECONDS
        )
    except TimeoutError:
        logger.warning("voice check: the voice provider did not answer in time")
        return None
