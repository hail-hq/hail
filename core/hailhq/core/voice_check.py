"""One check for a voice and a language, before a call or an agent save.

Used by agent create and update (``POST /v1/agents``, ``PATCH
/v1/agents/{id}``) and by ``POST /v1/calls``. It refuses only what fails on
a call:

1. The workspace's own speech providers (no network): an active STT or TTS
   row that cannot serve the language needs fallback consent. Same rule the
   voicebot applies when it builds the call (``pipeline.build_tts``,
   ``build_session``).
2. The voice model (``ask_provider``): no model that would speak the call
   speaks the language.
3. The voice (``ask_provider`` and a ``voice_id``): no provider that would
   speak the call has this voice.

Every voice speaks every language its model supports (Cartesia: "Every voice
can speak every language the model supports"; ElevenLabs keeps a voice's
character across its model's languages), so a voice is never refused for its
language. The providers that would speak the call are the workspace's TTS
provider, plus Hail's own when its fallback is on or it cannot speak the
language; with no TTS provider, Hail's own providers for the language. A
provider that does not answer lets the request through (fail open), with a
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
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.voice_catalog import (
    VOICE_ID_SHAPE,
    elevenlabs_model_languages,
    voice_found,
)

__all__ = ["VoiceProblem", "check_voice_settings"]

logger = logging.getLogger(__name__)

# A call or a save waits at most this long for the providers. Longer: let it
# through.
VOICE_CHECK_TIMEOUT_SECONDS = 5.0

_KNOWN_PROVIDERS = ("cartesia", "elevenlabs")


@dataclasses.dataclass(frozen=True)
class VoiceProblem:
    """Why the voice settings cannot work. ``field`` is the voice_config key."""

    field: Literal["language", "voice_id"]
    message: str


@dataclasses.dataclass(frozen=True)
class _Speaker:
    """One provider that would speak the call."""

    provider: str
    key: str
    model: str


def _provider_problem(
    language: str, tts: OrgProviderConfig | None, stt: OrgProviderConfig | None
) -> VoiceProblem | None:
    caps = SUPPORTED_LANGUAGES[language]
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


def _house(language: str | None) -> list[_Speaker]:
    keys = {
        "cartesia": (settings.cartesia_api_key, settings.cartesia_model),
        "elevenlabs": (settings.eleven_api_key, settings.elevenlabs_model),
    }
    return [
        _Speaker(p, *keys[p])
        for p in _KNOWN_PROVIDERS
        if p in tts_providers_for(language) and all(keys[p])
    ]


def _speakers(
    language: str | None, tts: OrgProviderConfig | None
) -> tuple[_Speaker | None, list[_Speaker]]:
    """The workspace's own speaker (or None) and Hail's, as
    ``pipeline.build_tts`` picks them."""
    if tts is None:
        return None, _house(language)
    if tts.provider not in tts_providers_for(language):
        # Only reachable with fallback on: the house chain speaks.
        return None, _house(language)
    house = _house(language) if tts.fallback_enabled else []
    if tts.provider not in _KNOWN_PROVIDERS:
        return None, house
    key = ""
    if tts.encrypted_api_key is not None:
        try:
            key = provider_cipher().decrypt(tts.encrypted_api_key)
        except (InvalidToken, SecretKeyMissing):
            logger.warning("voice check: workspace voice key unreadable")
            return None, house
    default_key, default_model = {
        "cartesia": (settings.cartesia_api_key, settings.cartesia_model),
        "elevenlabs": (settings.eleven_api_key, settings.elevenlabs_model),
    }[tts.provider]
    own = _Speaker(
        tts.provider,
        key or default_key,
        (tts.params or {}).get("model") or default_model,
    )
    return (own if own.key and own.model else None), house


async def _model_speaks(speaker: _Speaker, language: str) -> bool | None:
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


async def _has_voice(speaker: _Speaker, voice_id: str) -> bool | None:
    """Whether the speaker has the voice; None: no answer."""
    try:
        return await voice_found(speaker.provider, voice_id, speaker.key)
    except Exception:  # fail open on any provider fault
        logger.warning("voice check: %s did not answer", speaker.provider)
        return None


def _model_problem(language: str) -> VoiceProblem:
    return VoiceProblem(
        "language",
        f"Your workspace's voice model cannot speak "
        f"{SUPPORTED_LANGUAGES[language].name}. Pick another language, or "
        "change the model in Call settings, Advanced.",
    )


async def _ask_providers(
    language: str | None, voice_id: str | None, tts: OrgProviderConfig | None
) -> VoiceProblem | None:
    own, house = _speakers(language, tts)
    speakers = [s for s in (own, *house) if s is not None]
    if not speakers:
        return None
    if voice_id and not VOICE_ID_SHAPE.fullmatch(voice_id):
        return _not_found()
    # The model lists matter only to refuse the workspace's model (no house
    # chain behind it) or to tell a voice's provider; otherwise none is read.
    if language is not None and (voice_id or (own is not None and not house)):
        speaks = list(
            await asyncio.gather(*(_model_speaks(s, language) for s in speakers))
        )
    else:
        speaks = [None] * len(speakers)
    if own is not None and speaks[0] is False and not house:
        return _model_problem(language)
    if not voice_id:
        return None
    found = await asyncio.gather(*(_has_voice(s, voice_id) for s in speakers))
    if any(f is True and ok is not False for f, ok in zip(found, speaks, strict=True)):
        return None
    if None in found:
        return None  # a provider did not answer: let it through
    if own is not None and found[0] is True:
        # Only the workspace's own provider has the voice, and its model
        # cannot speak the language.
        return _model_problem(language)
    return _not_found()


def _not_found() -> VoiceProblem:
    return VoiceProblem("voice_id", "We could not find this voice. Pick another voice.")


async def check_voice_settings(
    rows: dict[str, OrgProviderConfig],
    language: str | None,
    voice_id: str | None = None,
    *,
    ask_provider: bool = False,
) -> VoiceProblem | None:
    """The first reason a call cannot speak ``language`` (in ``voice_id``).

    ``rows`` are the workspace's active provider rows by layer
    (``load_org_provider_configs``). Steps 2 and 3 (see the module) run only
    with ``ask_provider``; they wait at most ``VOICE_CHECK_TIMEOUT_SECONDS``.
    No ``language``: the call speaks the providers' default (English), so
    only the voice is looked up.
    """
    if language is not None:
        if language not in SUPPORTED_LANGUAGES:
            return None
        problem = _provider_problem(language, rows.get("tts"), rows.get("stt"))
        if problem is not None:
            return problem
    if not ask_provider:
        return None
    try:
        return await asyncio.wait_for(
            _ask_providers(language, voice_id, rows.get("tts")),
            VOICE_CHECK_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning("voice check: providers did not answer in time")
        return None
