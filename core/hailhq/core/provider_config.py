"""Per-org BYO provider config: layer vocabulary, param schemas, cipher.

The single source of truth for what each pipeline layer accepts. Routes
(``api/routes/internal/provider_config``) validate writes through
``PARAMS_BY_LAYER``; the voicebot resolves reads through
``load_org_provider_configs``. Model names are free text everywhere, the
live key validation (``provider_validation``) is what proves a key+model
pair works, never a hardcoded list.
"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from hailhq.core import google_cloud
from hailhq.core.approved_voices import approved_voice_ids
from hailhq.core.config import settings
from hailhq.core.languages import Language, TTSProvider
from hailhq.core.models import OrgProviderConfig
from hailhq.core.secret_cipher import SecretCipher
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "LAYERS",
    "PARAMS_BY_LAYER",
    "LLMParams",
    "STTParams",
    "TTSParams",
    "answers_on_own_model",
    "last4",
    "load_org_provider_configs",
    "provider_cipher",
]

LAYERS: tuple[str, ...] = ("llm", "tts", "stt")

TTS_PRESET_MODELS = {
    "gemini": "gemini-3.8-flash-tts",
    "xai": "tts",
    "assemblyai": "assemblyai-tts-1",
}


def tts_preset(provider: str) -> tuple[str, str]:
    """Return the configured voice and house key for a preset provider.
    Gemini has no house key: Hail's Google Cloud service account speaks it."""
    return {
        "gemini": (settings.gemini_voice_id, ""),
        "xai": ("ara", settings.xai_api_key),
        "assemblyai": ("aai-audrey", settings.assemblyai_api_key),
    }[provider]


def tts_preset_configured(provider: str) -> bool:
    if provider == "gemini":
        return google_cloud.configured()
    return bool(tts_preset(provider)[1].strip())


def configured_house_voice_provider(voice_id: str | None) -> TTSProvider | None:
    """The provider of one of Hail's approved or default voices.

    Approved voices are found in every language: an agent or call often has
    no language of its own, or speaks another language than its voice's list.
    """
    if not voice_id:
        return None
    providers: set[TTSProvider] = {
        provider
        for provider in ("cartesia", "elevenlabs")
        if voice_id in approved_voice_ids(provider)
    }
    if voice_id == settings.cartesia_voice_id:
        providers.add("cartesia")
    if voice_id == settings.elevenlabs_voice_id:
        providers.add("elevenlabs")
    return providers.pop() if len(providers) == 1 else None


class LLMParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["openai-compatible", "anthropic", "google"]
    base_url: str | None = None
    model: str

    @field_validator("base_url")
    @classmethod
    def _base_url_is_public_https(cls, v: str | None) -> str | None:
        """Cheap syntactic check only, no name resolution.

        Mirrors ``LLMConfig``'s check in ``core/hailhq/core/schemas.py``: it
        catches an obviously-unsafe value immediately on save. The full
        resolving SSRF check (``assert_public_https_url``) is deliberately
        NOT run here, this validator runs synchronously on whichever event
        loop calls it, and that check does blocking DNS. The resolving check
        still runs, off the event loop, in ``resolve_org_configs`` before
        this config is ever used to build an LLM.
        """
        if v is None:
            return v
        parts = urlsplit(v)
        if parts.scheme != "https":
            raise ValueError(f"base_url must use https, got '{parts.scheme or v}'")
        if not parts.hostname:
            raise ValueError("base_url has no host")
        return v

    @model_validator(mode="after")
    def _base_url_matches_provider(self) -> LLMParams:
        if self.provider == "openai-compatible" and not self.base_url:
            raise ValueError("base_url is required for openai-compatible")
        if self.provider != "openai-compatible" and self.base_url:
            raise ValueError("base_url only applies to openai-compatible")
        return self


class TTSParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: TTSProvider
    voice_id: str | None = None
    model: str | None = None
    # Default spoken language for the workspace. A call or agent can override it.
    language: Language | None = None


class STTParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["deepgram", "speechmatics"]
    model: str | None = None
    # Legacy Speechmatics inputs normalize to Agent STT's actual model so the
    # API response reflects what will run. Existing stored rows are also handled
    # by the worker; no migration is needed for old configurations.
    operating_point: Literal["enhanced", "standard"] | None = None

    @model_validator(mode="after")
    def _operating_point_is_speechmatics_only(self) -> STTParams:
        if self.provider != "speechmatics" and self.operating_point is not None:
            raise ValueError("operating_point only applies to speechmatics")
        if self.provider == "speechmatics" and (
            self.model is not None or self.operating_point is not None
        ):
            supported = settings.speechmatics_model
            if not supported:
                raise ValueError("SPEECHMATICS_MODEL is not set")
            if self.model not in (None, supported):
                raise ValueError(f"Speechmatics Agent STT supports model {supported}")
            if self.operating_point is not None:
                self.model = supported
                self.operating_point = None
        return self


PARAMS_BY_LAYER: dict[str, type[BaseModel]] = {
    "llm": LLMParams,
    "tts": TTSParams,
    "stt": STTParams,
}


def provider_cipher() -> SecretCipher:
    """Cipher for provider keys. Raises SecretKeyMissing when unset."""
    return SecretCipher(settings.hail_provider_secret_key)


def last4(key: str) -> str:
    return key[-4:]


async def load_org_provider_configs(
    session: AsyncSession, organization_id: UUID
) -> dict[str, OrgProviderConfig]:
    rows = (
        (
            await session.execute(
                select(OrgProviderConfig).where(
                    OrgProviderConfig.organization_id == organization_id,
                    OrgProviderConfig.is_active,
                )
            )
        )
        .scalars()
        .all()
    )
    return {row.layer: row for row in rows}


async def answers_on_own_model(session: AsyncSession, organization_id: UUID) -> bool:
    """True when the workspace's texts and emails only ever run on its own model
    and key: with the fallback on, one of Hail's models can answer instead."""
    row = (await load_org_provider_configs(session, organization_id)).get("llm")
    return (
        row is not None
        and row.encrypted_api_key is not None
        and not row.fallback_enabled
    )


async def own_tts_key_provider(
    session: AsyncSession, organization_id: UUID
) -> str | None:
    """The provider of the workspace's active speech key, if it saved one."""
    row = (await load_org_provider_configs(session, organization_id)).get("tts")
    return row.provider if row is not None and row.encrypted_api_key else None


async def workspace_voice_language(
    session: AsyncSession, organization_id: UUID
) -> str | None:
    """The language of the workspace's active voice, which calls of an agent
    with no language of its own speak. None when it set none."""
    row = (await load_org_provider_configs(session, organization_id)).get("tts")
    return (row.params or {}).get("language") if row is not None else None
