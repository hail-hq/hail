"""Authenticated catalogue, fixed-text samples, and first-line playback.

Previews speak fixed text only: one greeting per language, for the current
three recommendations. They are shared in memory across orgs for one hour
(at most three, plus one per speech preset, per supported language).

The line route speaks only a workspace's own first line, at most 400
characters, in a catalogue voice. The website calls it after it checks the
session, org membership, and a per-user rate limit. Lines are cached in
memory for one hour, at most 256 at a time. No provider key reaches the
browser.

The workspace-line route plays a saved first line in the voice a call would
use: it reads the workspace's speech row and, given an agent, that agent's
saved voice from the database, then tries the voices a call tries, in order
(``playback_voices``), on Hail's keys only.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import time
import unicodedata
import wave
from collections import OrderedDict
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.approved_voices import ACCENTS
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.languages import (
    SUPPORTED_LANGUAGES,
    Language,
    TTSProvider,
    elevenlabs_language,
)
from hailhq.core.models import Agent
from hailhq.core.provider_config import TTS_PRESET_MODELS, load_org_provider_configs
from hailhq.core.urls import join_url
from hailhq.core.voice_catalog import (
    ELEVENLABS_SPEECH_URL,
    HEADERS_VERSION,
    SAMPLE_RATE,
    PlaybackUnavailable,
    language_accent,
    playback_voices,
    synthesize_preset,
    voice_catalogue,
    voice_url_segment,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/voices",
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)
# Key: provider, model, language, voice id, sha256 of the spoken text.
_Key = tuple[str, str, str, str, str]
_Cache = OrderedDict[_Key, tuple[float, bytes]]
_samples: _Cache = OrderedDict()
_lines: _Cache = OrderedDict()
_LINE_CAP = 256
# Total time for one saved-line playback, across every voice it tries.
_WORKSPACE_LINE_SECONDS = 25.0
# One lock per sample: concurrent first listens synthesize once, and a slow
# provider never blocks other samples or cache hits. A lock lives only while
# a request holds or waits on it, so the map holds in-flight samples only.
_sample_locks: dict[_Key, tuple[asyncio.Lock, int]] = {}
_HELLO = {
    "ar": "مرحباً، كيف يمكنني مساعدتك اليوم؟",
    "bg": "Здравейте, как мога да ви помогна днес?",
    "bn": "হ্যালো, আজ আমি আপনাকে কীভাবে সাহায্য করতে পারি?",
    "cs": "Dobrý den, jak vám dnes mohu pomoci?",
    "da": "Hej, hvordan kan jeg hjælpe dig i dag?",
    "de": "Hallo, wie kann ich Ihnen heute helfen?",
    "el": "Γεια σας, πώς μπορώ να σας βοηθήσω σήμερα;",
    "en": "Hello, thanks for calling. How can I help you today?",
    "es": "Hola, gracias por llamar. ¿Cómo puedo ayudarte hoy?",
    "fi": "Hei, miten voin auttaa sinua tänään?",
    "fr": "Bonjour, merci de votre appel. Comment puis-je vous aider aujourd'hui ?",
    "gu": "નમસ્તે, આજે હું તમને કેવી રીતે મદદ કરી શકું?",
    "he": "שלום, איך אוכל לעזור לך היום?",
    "hi": "नमस्ते, आज मैं आपकी कैसे मदद कर सकता हूँ?",
    "hr": "Dobar dan, kako vam danas mogu pomoći?",
    "hu": "Üdvözlöm, hogyan segíthetek ma?",
    "id": "Halo, bagaimana saya bisa membantu Anda hari ini?",
    "it": "Buongiorno, come posso aiutarla oggi?",
    "ja": "こんにちは。今日はどのようなご用件でしょうか。",
    "kn": "ನಮಸ್ಕಾರ, ಇಂದು ನಾನು ನಿಮಗೆ ಹೇಗೆ ಸಹಾಯ ಮಾಡಬಹುದು?",
    "ko": "안녕하세요. 오늘 무엇을 도와드릴까요?",
    "mr": "नमस्कार, आज मी तुम्हाला कशी मदत करू शकतो?",
    "ms": "Helo, bagaimana saya boleh membantu anda hari ini?",
    "nl": "Hallo, hoe kan ik u vandaag helpen?",
    "no": "Hei, hvordan kan jeg hjelpe deg i dag?",
    "pl": "Dzień dobry, jak mogę dziś pomóc?",
    "pt": "Olá, como posso ajudar hoje?",
    "ro": "Bună ziua, cu ce vă pot ajuta astăzi?",
    "ru": "Здравствуйте, чем я могу вам помочь сегодня?",
    "sk": "Dobrý deň, ako vám dnes môžem pomôcť?",
    "sv": "Hej, hur kan jag hjälpa dig idag?",
    "ta": "வணக்கம், இன்று நான் உங்களுக்கு எப்படி உதவ முடியும்?",
    "te": "నమస్కారం, ఈ రోజు నేను మీకు ఎలా సహాయపడగలను?",
    "th": "สวัสดีค่ะ วันนี้มีอะไรให้ช่วยไหมคะ",
    "tl": "Kumusta, paano kita matutulungan ngayon?",
    "tr": "Merhaba, bugün size nasıl yardımcı olabilirim?",
    "uk": "Вітаю, чим я можу вам допомогти сьогодні?",
    "vi": "Xin chào, hôm nay tôi có thể giúp gì cho bạn?",
    "zh": "您好，今天有什么可以帮您？",
}


@router.get("")
async def list_voices(
    language: Language = "en",
    include_direct: bool = False,
    accent: Annotated[str | None, Query(pattern=r"^[A-Z]{2}$")] = None,
) -> dict:
    if accent is not None:
        try:
            language_accent(language, accent)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    try:
        return await voice_catalogue(
            language, include_direct=include_direct, accent=accent
        )
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            503, "Voice choices could not load. Try again or keep your current voice."
        ) from exc


class PreviewIn(BaseModel):
    language: Language
    provider: TTSProvider
    voice_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    # The regional accent the voice is offered under (GB), as in the list.
    accent: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")


def _one_line(text: str) -> str:
    if any(unicodedata.category(char) == "Cc" for char in text):
        raise ValueError("Use one line of text without control characters.")
    return text


class LineIn(PreviewIn):
    provider: Literal["cartesia", "elevenlabs"]
    text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
    ]

    @field_validator("text")
    @classmethod
    def _no_control_characters(cls, text: str) -> str:
        return _one_line(text)


async def _catalogue_model(body: PreviewIn) -> str:
    catalogue = await voice_catalogue(
        body.language,
        include_direct=body.provider in TTS_PRESET_MODELS,
        accent=body.accent,
    )
    choice = next(
        (
            v
            for v in catalogue["voices"]
            if v["id"] == body.voice_id and v["provider"] == body.provider
        ),
        None,
    )
    if choice is None:
        raise HTTPException(422, "Choose one of the suggested voices.")
    return choice["model"]


def _wav(audio: bytes) -> Response:
    return Response(
        audio,
        media_type="audio/wav",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/preview")
async def preview_voice(body: PreviewIn) -> Response:
    if body.accent is not None:
        try:
            accent = language_accent(body.language, body.accent)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if body.provider not in {voice.provider for voice in accent.voices}:
            raise HTTPException(422, "Choose one of the suggested voices.")
    try:
        model = await _catalogue_model(body)
        text = _HELLO[body.language]
        # Every suggested voice's sample fits: 3 picks and each preset per
        # language, plus each accent's own voices.
        cap = (3 + len(TTS_PRESET_MODELS)) * len(SUPPORTED_LANGUAGES) + sum(
            len(accent.voices) for accent in ACCENTS
        )
        return _wav(await _audio(body, model, text, _samples, cap))
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "This sample could not play. Try again.") from exc


@router.post("/line")
async def speak_line(body: LineIn) -> Response:
    try:
        model = await _catalogue_model(body)
        return _wav(await _audio(body, model, body.text, _lines, _LINE_CAP))
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "This line could not play. Try again.") from exc


class WorkspaceLineIn(BaseModel):
    """A saved first line, played in the voice the workspace's calls use."""

    model_config = ConfigDict(extra="forbid")
    organization_id: UUID
    text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
    ]
    # The agent whose saved voice speaks; the API loads it, scoped to the
    # organization. Omitted: the workspace's saved voice.
    agent_id: UUID | None = None

    @field_validator("text")
    @classmethod
    def _no_control_characters(cls, text: str) -> str:
        return _one_line(text)


def _model(provider: str) -> str:
    if provider in TTS_PRESET_MODELS:
        return TTS_PRESET_MODELS[provider]
    return (
        settings.cartesia_model if provider == "cartesia" else settings.elevenlabs_model
    )


@router.post("/workspace-line")
async def speak_workspace_line(
    body: WorkspaceLineIn,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Play a saved first line as a call would: the saved voice, then the
    backups a call would use (``playback_voices``), on Hail's keys only."""
    row = (await load_org_provider_configs(db, body.organization_id)).get("tts")
    params = dict(row.params or {}) if row is not None else {}
    # Only saved voices play: the caller names an agent, never a voice.
    saved: dict = {}
    if body.agent_id is not None:
        agent = await db.scalar(
            select(Agent).where(
                Agent.id == body.agent_id,
                Agent.organization_id == body.organization_id,
            )
        )
        if agent is None:
            raise HTTPException(404, "Agent not found.")
        saved = dict(agent.voice_config or {})
    language = saved.get("language") or params.get("language") or "en"
    if language not in SUPPORTED_LANGUAGES:
        language = "en"
    try:
        voices = playback_voices(
            row.provider if row is not None else None,
            params,
            bool(row is not None and row.encrypted_api_key),
            saved.get("voice_id") or None,
            saved.get("voice_provider") or None,
            language,
            row_fallback_enabled=bool(row is not None and row.fallback_enabled),
        )
    except PlaybackUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
    # One deadline for every voice tried, well inside a web request.
    deadline = time.monotonic() + _WORKSPACE_LINE_SECONDS
    for provider, voice_id in voices:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            # A saved voice id that fails PreviewIn's checks is skipped too.
            sample = PreviewIn(language=language, provider=provider, voice_id=voice_id)
            # A call moves to its next voice when one fails: so does playback.
            audio = await asyncio.wait_for(
                _audio(sample, _model(provider), body.text, _lines, _LINE_CAP), left
            )
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            logger.warning(
                "Saved line playback: %s could not speak (%s).",
                provider,
                type(exc).__name__,
            )
            continue
        return _wav(audio)
    raise HTTPException(503, "This line could not play. Try again.")


async def _audio(
    body: PreviewIn, model: str, text: str, cache: _Cache, cap: int
) -> bytes:
    digest = hashlib.sha256(text.encode()).hexdigest()
    cache_key = (body.provider, model, body.language, body.voice_id, digest)
    lock, users = _sample_locks.get(cache_key, (asyncio.Lock(), 0))
    _sample_locks[cache_key] = (lock, users + 1)
    try:
        async with lock:
            cached = cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < 3600:
                cache.move_to_end(cache_key)
                return cached[1]
            audio = await _synthesize(body, model, text)
            cache[cache_key] = (time.monotonic(), audio)
            cache.move_to_end(cache_key)
            while len(cache) > cap:
                cache.popitem(last=False)
            return audio
    finally:
        lock, users = _sample_locks[cache_key]
        if users == 1:
            del _sample_locks[cache_key]
        else:
            _sample_locks[cache_key] = (lock, users - 1)


async def _synthesize(body: PreviewIn, model: str, text: str) -> bytes:
    async with httpx.AsyncClient(timeout=20) as client:
        if body.provider == "cartesia":
            response = await client.post(
                "https://api.cartesia.ai/tts/bytes",
                headers={
                    "Authorization": f"Bearer {settings.cartesia_api_key}",
                    "Cartesia-Version": HEADERS_VERSION,
                },
                json={
                    "model_id": model,
                    "transcript": text,
                    "language": body.language,
                    "voice": body.voice_id,
                    "output_format": {
                        "container": "wav",
                        "encoding": "pcm_s16le",
                        "sample_rate": 24000,
                    },
                },
            )
            response.raise_for_status()
            return response.content
        if body.provider in TTS_PRESET_MODELS:
            pcm = await synthesize_preset(
                client, body.provider, body.voice_id, text, language=body.language
            )
            if not pcm:
                raise ValueError("No sample audio was returned.")
        else:
            segment = voice_url_segment(body.voice_id)
            if segment is None:
                raise ValueError("not a plain voice id")
            response = await client.post(
                join_url(ELEVENLABS_SPEECH_URL, segment),
                headers={"xi-api-key": settings.eleven_api_key},
                params={"output_format": "pcm_24000"},
                json={
                    "model_id": model,
                    "text": text,
                    "language_code": elevenlabs_language(body.language),
                },
            )
            response.raise_for_status()
            pcm = response.content
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(pcm)
        return output.getvalue()
