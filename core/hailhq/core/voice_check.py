"""One check for a voice and a language, before a call or an agent save.

Used by agent create and update (``POST /v1/agents``, ``PATCH
/v1/agents/{id}``) and by ``POST /v1/calls``. Two parts:

1. The workspace's own speech providers (no network): an active STT or TTS
   row that cannot serve the language needs fallback consent. Same rule the
   voicebot applies when it builds the call (``pipeline.build_tts``,
   ``build_session``).
2. The voice itself (asks the provider): ``validate_voice_language`` from
   ``voice_catalog``, with the key and model that will speak the call. A
   ``voice_id`` goes to the workspace's TTS provider, or, with none (or one
   that cannot speak the language and fallback on), to each house provider
   that serves the language. Only a provider that finds the voice and says it
   cannot speak the language refuses it. A provider that does not answer,
   errors, or does not know the voice lets it through (fail open), with a
   warning in the log.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
from typing import Literal

import httpx
from cryptography.fernet import InvalidToken
from hailhq.core.config import settings
from hailhq.core.languages import CARTESIA_MODEL_LANGUAGES, SUPPORTED_LANGUAGES
from hailhq.core.models import OrgProviderConfig
from hailhq.core.provider_config import provider_cipher
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.voice_catalog import validate_voice_language

__all__ = ["VoiceProblem", "check_voice_settings"]

logger = logging.getLogger(__name__)

# A call or a save waits at most this long for the provider. Longer: let it
# through.
VOICE_CHECK_TIMEOUT_SECONDS = 5.0

# Voice ids the provider lookup accepts (``validate_voice_language``).
_VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclasses.dataclass(frozen=True)
class VoiceProblem:
    """Why the voice settings cannot work. ``field`` is the voice_config key."""

    field: Literal["language", "voice_id"]
    message: str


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


def _house(provider: str) -> tuple[str, str]:
    """Hail's own key and model for ``provider``."""
    if provider == "cartesia":
        return settings.cartesia_api_key, settings.cartesia_model
    return settings.eleven_api_key, settings.elevenlabs_model


def _candidates(
    language: str, tts: OrgProviderConfig | None
) -> list[tuple[str, str, str]]:
    """(provider, key, model) for each provider that could speak the voice,
    as ``pipeline.build_tts`` picks them."""
    speaks = SUPPORTED_LANGUAGES[language].tts
    if tts is not None and tts.provider in speaks:
        key = None
        if tts.encrypted_api_key is not None:
            try:
                key = provider_cipher().decrypt(tts.encrypted_api_key)
            except (InvalidToken, SecretKeyMissing):
                logger.warning("voice check skipped: workspace voice key unreadable")
                return []
        house_key, house_model = _house(tts.provider)
        model = (tts.params or {}).get("model") or house_model
        return [(tts.provider, key or house_key, model)]
    return [
        (provider, *_house(provider))
        for provider in ("cartesia", "elevenlabs")
        if provider in speaks
    ]


def _can_ask(provider: str, key: str, model: str) -> bool:
    """A lookup whose ``not verified`` answer means the voice, not the setup."""
    if provider not in ("cartesia", "elevenlabs") or not key or not model:
        return False
    if provider == "cartesia":
        # An unreviewed model has no language list: no answer to trust.
        return model in settings.cartesia_model_languages or (
            model in CARTESIA_MODEL_LANGUAGES
        )
    return True


async def _ask(
    provider: str, voice_id: str, model: str, key: str, language: str
) -> Literal["speaks", "cannot", "unknown_voice", "no_answer"]:
    try:
        await asyncio.wait_for(
            validate_voice_language(provider, voice_id, model, key, language),
            VOICE_CHECK_TIMEOUT_SECONDS,
        )
    except json.JSONDecodeError:  # a ValueError, but the provider's fault
        return "no_answer"
    except ValueError:
        return "cannot"
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return "unknown_voice"
        return "no_answer"
    except Exception:  # fail open on any provider fault
        return "no_answer"
    return "speaks"


async def _voice_problem(
    voice_id: str, language: str, tts: OrgProviderConfig | None
) -> VoiceProblem | None:
    if not _VOICE_ID.fullmatch(voice_id):
        logger.warning("voice check skipped: voice id has an unexpected shape")
        return None
    asks = [c for c in _candidates(language, tts) if _can_ask(*c)]
    if not asks:
        logger.warning("voice check skipped: no provider to ask")
        return None
    answers = await asyncio.gather(
        *(_ask(p, voice_id, model, key, language) for p, key, model in asks)
    )
    by_provider = dict(zip((p for p, _, _ in asks), answers, strict=True))
    if "speaks" in answers:
        return None
    if "no_answer" in answers:
        logger.warning("voice check skipped: provider did not answer %s", by_provider)
        return None
    if "cannot" in answers:
        return VoiceProblem(
            "voice_id",
            f"This voice cannot speak {SUPPORTED_LANGUAGES[language].name}. "
            "Pick another voice or another language.",
        )
    logger.warning("voice check skipped: voice not found %s", by_provider)
    return None


async def check_voice_settings(
    rows: dict[str, OrgProviderConfig],
    language: str | None,
    voice_id: str | None = None,
) -> VoiceProblem | None:
    """The first problem with speaking ``language`` (in ``voice_id``), or None.

    ``rows`` are the workspace's active provider rows by layer
    (``load_org_provider_configs``). Pass ``voice_id`` only when the provider
    should be asked about it. No ``language``: nothing to check.
    """
    if language not in SUPPORTED_LANGUAGES:
        return None
    problem = _provider_problem(language, rows.get("tts"), rows.get("stt"))
    if problem is not None or not voice_id:
        return problem
    return await _voice_problem(voice_id, language, rows.get("tts"))
