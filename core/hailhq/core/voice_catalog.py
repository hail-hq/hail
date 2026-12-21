"""Provider catalogue discovery and a small, language-aware listening list.

No editorial voice IDs or description-keyword rankings. Walk all catalogue
pages, normalize verified language/accent data, then apply optional operator
preferences and deterministic metadata diversity. Availability is not a quality
score. See docs/voice-shortlists.md for sources and selection policy.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
from collections import defaultdict
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx
from hailhq.core import google_cloud
from hailhq.core.approved_voices import (
    ACCENTS,
    Accent,
    approved_voice_ids,
    approved_voices,
)
from hailhq.core.config import settings
from hailhq.core.languages import (
    CARTESIA_MODEL_LANGUAGES,
    SUPPORTED_LANGUAGES,
    elevenlabs_language,
    tts_providers_for,
    xai_language,
)
from hailhq.core.provider_config import (
    TTS_PRESET_MODELS,
    configured_house_voice_provider,
    tts_preset,
    tts_preset_configured,
)
from hailhq.core.schemas import VoiceConfig
from hailhq.core.urls import join_url

log = logging.getLogger(__name__)
HEADERS_VERSION = "2026-08-14"
_cache: dict[tuple[str, str, str], tuple[float, dict]] = {}
_catalogue_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
# ElevenLabs model lists by key fingerprint, for the API's voice check.
_model_cache: dict[str, tuple[float, list]] = {}
# Each preset provider keeps one saved default voice (tts_preset). Every other
# voice comes from the provider's own list, cached here. AssemblyAI has no list.
_PRESET_LIST_TTL = 900.0
_PRESET_LIST_RETRY_SECONDS = 60.0
_preset_lists: dict[str, tuple[float, list[dict]]] = {}
# When a provider's last list load failed. A failed load keeps the old list.
_preset_failed_at: dict[str, float] = {}
_preset_tasks: dict[str, asyncio.Task] = {}
SAMPLE_RATE = 24000


def language_options() -> list[dict]:
    """The pipeline registry, including languages with no house suggestions.

    Each language lists its regional accents (approved_voices.ACCENTS): the
    console shows each as its own entry, and finds a saved voice's entry by
    its ``voice_ids``.
    """
    return [
        {
            "code": code,
            "name": caps.name,
            "accents": [
                {
                    "code": accent.region,
                    "locale": accent.locale,
                    "name": accent.name,
                    "voice_ids": [v.voice_id for v in accent.voices],
                }
                for accent in ACCENTS
                # Accent voices are Gemini's: no accent where it cannot speak.
                if accent.language == code
                and "gemini" in caps.tts
                and tts_preset_configured("gemini")
            ],
        }
        for code, caps in sorted(
            SUPPORTED_LANGUAGES.items(), key=lambda row: row[1].name
        )
    ]


def language_accent(language: str, accent: str) -> Accent:
    """The accent ``accent`` (a region code, GB) of ``language``."""
    found = next(
        (a for a in ACCENTS if a.language == language and a.region == accent), None
    )
    if found is None:
        raise ValueError("Choose a supported accent")
    return found


async def _accent_voices(language: str, accent: Accent) -> list[dict]:
    """The accent's voices, in the order listed; [] when Gemini cannot speak."""
    if "gemini" not in SUPPORTED_LANGUAGES[language].tts:
        return []
    if not await preset_credentials_available("gemini"):
        return []
    rows = {row["id"].casefold(): row for row in await preset_voices("gemini")}
    choices = []
    for number, voice in enumerate(accent.voices, start=1):
        row = rows.get(voice.voice_id.casefold())
        if row is None and rows:
            # Gemini no longer lists it: a save would be refused.
            continue
        row = row or {}
        choices.append(
            {
                "provider": voice.provider,
                "model": TTS_PRESET_MODELS[voice.provider],
                "id": voice.voice_id,
                # Never the provider's own name ("Call Center Agent 3"): it
                # names the provider. People pick by accent and gender, so a
                # plain number, fixed by the voice's place in ACCENTS, will do.
                "name": f"Voice {number}",
                "gender": voice.gender,
                "language": language,
                # Gemini's regional accent of the voice (Manchester English).
                "description": row.get("accent") or "",
                # The console shows the label on each voice: its regional
                # accent tells the accent's voices apart.
                "accent": {
                    "label": row.get("accent") or accent.name,
                    "country_code": accent.region,
                },
                # Offered for its accent: the console shows its flag, no globe.
                "multilingual": False,
            }
        )
    return choices


def _base(locale: str) -> str:
    return locale.replace("_", "-").split("-")[0].lower()


def _accent(accents: list[dict]) -> dict | None:
    if len(accents) != 1:
        return None
    accent = accents[0]
    locale = str(accent.get("locale", "")).replace("_", "-").split("-")
    region = locale[-1] if len(locale) > 1 else ""
    region = (
        region.upper()
        if len(region) == 2 and region.isascii() and region.isalpha()
        else None
    )
    label = str(accent.get("accent") or "").replace("-", " ").strip().title()
    return {"label": label, "country_code": region} if label else None


def _matching_accents(row: dict, language: str) -> list[dict]:
    return [
        a
        for a in (row.get("accents") or [])
        if isinstance(a, dict) and _base(str(a.get("locale", ""))) == language
    ]


def voice_accent(row: dict, language: str) -> dict | None:
    """Report a supported target accent, including multilingual adaptations.

    is_native describes the original accent, not all supported languages.
    Avoid a flag when the base-language request has an ambiguous accent.
    """
    accents = _matching_accents(row, language)
    return _accent(accents)


def cartesia_choices(
    rows: list[dict], language: str, model: str, *, allow_private: bool = False
) -> list[dict]:
    allowed = settings.cartesia_model_languages.get(
        model, CARTESIA_MODEL_LANGUAGES.get(model, ())
    )
    if language not in allowed:
        return []
    choices = []
    for row in rows:
        if (
            (
                not allow_private
                and (row.get("is_owner") is True or row.get("access") != "public")
            )
            or row.get("status") != "active"
            or not row.get("id")
            or not row.get("name")
        ):
            continue
        accents = _matching_accents(row, language)
        # The primary language is provider metadata too; legacy entries may
        # have no accents. If accents exist, they must confirm the request.
        if not accents and (row.get("accents") or row.get("language") != language):
            continue
        choices.append(
            {
                "id": row["id"],
                "provider": "cartesia",
                "model": model,
                "name": row["name"],
                "description": row.get("description") or "",
                "gender": row.get("gender") or "",
                "language": language,
                "accent": voice_accent(row, language),
                "original_language": row.get("language") == language,
            }
        )
    return choices


def elevenlabs_choices(
    rows: list[dict],
    models: list[dict],
    language: str,
    model: str,
    *,
    allow_private: bool = False,
) -> list[dict]:
    capability = next(
        (
            m
            for m in models
            if m.get("model_id") == model and m.get("can_do_text_to_speech") is True
        ),
        None,
    )
    code = elevenlabs_language(language)
    if not capability or code not in {
        l.get("language_id") for l in capability.get("languages", [])
    }:
        return []
    choices = []
    for row in rows:
        # Hail's approved voices only: never a private clone on the account,
        # a library voice nobody approved, or a default voice ElevenLabs
        # retires (on December 31, 2026).
        if (
            (
                not allow_private
                and row.get("voice_id") not in approved_voice_ids("elevenlabs")
            )
            or not row.get("voice_id")
            or not row.get("name")
        ):
            continue
        verified = [
            v
            for v in (row.get("verified_languages") or [])
            if isinstance(v, dict)
            and v.get("language") == code
            and v.get("model_id") == model
        ]
        if not verified:
            continue
        labels = row.get("labels") or {}
        choices.append(
            {
                "id": row["voice_id"],
                "provider": "elevenlabs",
                "model": model,
                "name": row["name"],
                "description": row.get("description") or "",
                "gender": {
                    "male": "masculine",
                    "female": "feminine",
                    "neutral": "gender_neutral",
                }.get(labels.get("gender"), ""),
                "language": language,
                "accent": _accent(verified),
                "original_language": labels.get("language") == code,
            }
        )
    return choices


def shortlist(choices: list[dict], language: str) -> list[dict]:
    """Up to three compatible choices; Hail's approved voices, else variety."""

    def identity(voice):
        return voice["provider"], voice["id"]

    available = {identity(v): v for v in choices if v["language"] == language}
    approved = [
        available[(p.provider, p.voice_id)]
        for p in approved_voices(language)
        if (p.provider, p.voice_id) in available
    ]
    if approved:
        # A language with approved voices offers only those.
        return [
            {k: v for k, v in row.items() if k != "original_language"}
            for row in approved[:3]
        ]
    selected: list[dict] = []
    preferred: list[tuple[str, str]] = []
    # Preserve a compatible configured default without pinning any voice ID.
    preferred.extend(
        [
            ("cartesia", settings.cartesia_voice_id),
            ("elevenlabs", settings.elevenlabs_voice_id),
        ]
    )
    for key in preferred:
        if key in available and available[key] not in selected and len(selected) < 3:
            selected.append(available[key])
    while len(selected) < 3:
        candidates = [v for v in available.values() if v not in selected]
        if not candidates:
            break

        def rank(voice):
            genders = {v["gender"] for v in selected if v["gender"]}
            providers = {v["provider"] for v in selected}
            accents = {(v.get("accent") or {}).get("country_code") for v in selected}
            return (
                not voice.get("original_language", False),
                not bool(voice["gender"]) or voice["gender"] in genders,
                voice["provider"] in providers,
                (voice.get("accent") or {}).get("country_code") in accents,
                voice["name"].casefold(),
                voice["provider"],
                voice["id"],
            )

        selected.append(min(candidates, key=rank))
    return [
        {k: v for k, v in row.items() if k != "original_language"} for row in selected
    ]


async def _pages(client: httpx.AsyncClient, provider: str) -> list[dict]:
    """Never silently rank only page one or accept a looping/broken cursor."""
    if provider == "cartesia":
        url, items, cursor = "https://api.cartesia.ai/voices", "data", "starting_after"
        params = {"limit": 100, "is_owner": "false"}
    else:
        url, items, cursor = (
            "https://api.elevenlabs.io/v2/voices",
            "voices",
            "next_page_token",
        )
        # Every voice saved on the account: the default voices, and the
        # approved library voices Hail saved there.
        params = {"page_size": 100, "include_total_count": "false"}
    rows, seen = [], set()
    for _ in range(100):
        response = await client.get(url, params=params)
        response.raise_for_status()
        body = response.json()
        page = body.get(items)
        if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
            raise ValueError("Invalid voice catalogue page")
        rows.extend(page)
        if not body.get("has_more"):
            return rows
        token = body.get("next_page" if provider == "cartesia" else "next_page_token")
        if not token or token in seen:
            raise ValueError("Voice catalogue pagination did not advance")
        seen.add(token)
        params[cursor] = token
    raise ValueError("Voice catalogue pagination exceeded its request budget")


async def _provider_catalogue(provider: str, model: str, key: str) -> dict:
    cache_key = (provider, model, hashlib.sha256(key.encode()).hexdigest())
    async with _catalogue_locks[provider]:
        cached = _cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 900:
            return cached[1]
        async with httpx.AsyncClient(
            timeout=15, headers=_headers(provider, key)
        ) as client:
            rows = await _pages(client, provider)
            models = []
            if provider == "elevenlabs":
                response = await client.get(ELEVENLABS_MODELS_URL)
                response.raise_for_status()
                models = response.json()
                if not isinstance(models, list) or not all(
                    isinstance(row, dict) for row in models
                ):
                    raise ValueError("Invalid model catalogue")
        result = {"rows": rows, "models": models}
        _cache[cache_key] = (time.monotonic(), result)
        if len(_cache) > 8:
            del _cache[next(iter(_cache))]
        return result


async def voice_catalogue(
    language: str, *, include_direct: bool = False, accent: str | None = None
) -> dict:
    """The voices the picker offers for ``language``.

    With ``accent`` (a region code), only that accent's voices, its first
    voice the default. They are Gemini voices, so ``include_direct`` does not
    apply: only consoles that send ``accent`` get them.
    """
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Choose a supported language")
    if accent is not None:
        voices = await _accent_voices(language, language_accent(language, accent))
        return {
            "voices": voices,
            "languages": language_options(),
            # The accent's voices could not load: Retry, as for a provider.
            "partial": not voices,
            "default_voice": (
                {"provider": voices[0]["provider"], "id": voices[0]["id"]}
                if voices
                else None
            ),
        }
    providers = [
        (p, model, key)
        for p, model, key in [
            ("cartesia", settings.cartesia_model, settings.cartesia_api_key),
            ("elevenlabs", settings.elevenlabs_model, settings.eleven_api_key),
        ]
        if key and model and p in SUPPORTED_LANGUAGES[language].tts
    ]
    results = await asyncio.gather(
        *[_provider_catalogue(*p) for p in providers], return_exceptions=True
    )
    choices, partial = [], False
    for (provider, model, _), result in zip(providers, results, strict=True):
        if isinstance(result, Exception):
            log.warning("Voice catalogue could not load for %s", provider)
            partial = True
            continue
        if provider == "cartesia":
            choices.extend(cartesia_choices(result["rows"], language, model))
        else:
            choices.extend(
                elevenlabs_choices(result["rows"], result["models"], language, model)
            )
    voices = shortlist(choices, language)
    default = next(
        (
            v
            for v in voices
            if v["provider"] == "cartesia" and v["id"] == settings.cartesia_voice_id
        ),
        None,
    )
    if not default and not settings.cartesia_api_key:
        default = next(
            (
                v
                for v in voices
                if v["provider"] == "elevenlabs"
                and v["id"] == settings.elevenlabs_voice_id
            ),
            None,
        )
    if include_direct:
        # Older consoles only accept the two original provider IDs.
        presets = [
            choice
            for provider in TTS_PRESET_MODELS
            if (choice := await _preset_choice(provider, language))
        ]
        # Gemini (Charon) leads in every language it speaks and is the
        # default there; the other preset voices follow the list.
        gemini = [p for p in presets if p["provider"] == "gemini"]
        others = [p for p in presets if p["provider"] != "gemini"]
        if gemini:
            default = gemini[0]
        voices = [*gemini, *voices, *others]
    approved = {(v.provider, v.voice_id) for v in approved_voices(language)}
    first_approved = next(
        (v for v in voices if (v["provider"], v["id"]) in approved), None
    )
    # Calls with no saved voice speak Charon where Gemini speaks the language,
    # else the first approved voice, as build_tts does.
    gemini_speaks = "gemini" in SUPPORTED_LANGUAGES[language].tts and (
        tts_preset_configured("gemini")
    )
    if first_approved and not gemini_speaks:
        default = first_approved
    return {
        "voices": voices,
        "languages": language_options(),
        "partial": partial,
        "default_voice": (
            {"provider": default["provider"], "id": default["id"]} if default else None
        ),
    }


# Providers whose voices a list can name. Any other provider's voices
# (Cartesia, ElevenLabs, AssemblyAI) are only known from the client.
_LISTED_PROVIDERS = frozenset({"gemini", "xai"})


def _list_key(provider: str) -> str:
    """The key the list loads with; for Gemini, the Google Cloud project whose
    service account signs the request. Empty: no list."""
    if provider == "gemini":
        return google_cloud.project()
    return settings.xai_api_key.strip() if provider == "xai" else ""


async def _fetch_preset_voices(provider: str, key: str) -> list[dict]:
    """One provider's voices as {id, name, gender, locale, accent}; locale None
    = any; accent is Gemini's regional accent (Manchester English), else "".
    ``key`` is xAI's key; Gemini's list signs in as the Google Cloud service
    account."""
    async with httpx.AsyncClient(timeout=15) as client:
        if provider == "xai":
            # https://docs.x.ai/developers/rest-api-reference/inference/voice
            response = await client.get(
                "https://api.x.ai/v1/tts/voices",
                headers={"Authorization": f"Bearer {key}"},
            )
            response.raise_for_status()
            body = response.json()
            rows = body.get("voices") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise TypeError("Invalid voice list")
            # Every xAI voice speaks every language xAI supports.
            return [
                {
                    "id": row["voice_id"],
                    "name": row.get("name") or row["voice_id"],
                    "gender": "",
                    "locale": None,
                    "accent": "",
                }
                for row in rows
                if isinstance(row, dict) and isinstance(row.get("voice_id"), str)
            ]
        # https://ai.google.dev/gemini-api/docs/speech-generation (GET voices)
        voices, token, seen = [], None, set()
        for _ in range(20):
            params: dict[str, str | int] = {"page_size": 1000}
            if token:
                params["page_token"] = token
            url = "https://generativelanguage.googleapis.com/v1beta/voices"
            response = await client.get(
                url, headers=await google_cloud.auth_headers(url), params=params
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise TypeError("Invalid voice list")
            rows = body.get("voices")
            if not isinstance(rows, list):
                raise TypeError("Invalid voice list")
            voices.extend(
                {
                    "id": row["id"],
                    "name": row.get("display_name") or row["id"],
                    "gender": row.get("gender") or "",
                    "locale": row.get("language_code") or None,
                    "accent": row.get("accent") or "",
                }
                for row in rows
                if isinstance(row, dict) and isinstance(row.get("id"), str)
            )
            token = body.get("next_page_token")
            if not token:
                return voices
            if token in seen:
                raise ValueError("Voice list pagination did not advance")
            seen.add(token)
        raise ValueError("Voice list pagination exceeded its request budget")


async def _refresh_preset_voices(provider: str, key: str) -> list[dict]:
    try:
        rows = await _fetch_preset_voices(provider, key)
    except Exception:
        # Fail open: keep the last good list, and wait before asking again.
        log.warning("Voice list could not load for %s", provider, exc_info=True)
        _preset_failed_at[provider] = time.monotonic()
        cached = _preset_lists.get(provider)
        return cached[1] if cached else []
    _preset_failed_at.pop(provider, None)
    _preset_lists[provider] = (time.monotonic(), rows)
    return rows


async def preset_voices(provider: str, *, timeout: float | None = 10.0) -> list[dict]:
    """The provider's live voices; [] when it has no list or it is unavailable.

    A failed load is not retried for a minute and keeps the last good list.
    An old list is returned at once while a new one loads. A load that
    outlives ``timeout`` keeps running while its event loop runs, so the next
    caller gets its result; the worker's startup warmup ends with its loop.
    """
    key = _list_key(provider)
    if not key:
        return []
    cached = _preset_lists.get(provider)
    now = time.monotonic()
    if cached and now - cached[0] < _PRESET_LIST_TTL:
        return cached[1]
    failed_at = _preset_failed_at.get(provider)
    if failed_at is not None and now - failed_at < _PRESET_LIST_RETRY_SECONDS:
        return cached[1] if cached else []
    loop = asyncio.get_running_loop()
    task = _preset_tasks.get(provider)
    if task is None or task.done() or task.get_loop() is not loop:
        task = loop.create_task(_refresh_preset_voices(provider, key))
        _preset_tasks[provider] = task
    if cached:
        return cached[1]
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        return []


def reset_preset_voice_cache() -> None:
    """Forget loaded voice lists (tests, and a key change in one process)."""
    _preset_lists.clear()
    _preset_failed_at.clear()
    _preset_tasks.clear()


def _same_voice(provider: str, a: str, b: str) -> bool:
    # Gemini voice names match in any case ("Charon" and "charon").
    return a.casefold() == b.casefold() if provider == "gemini" else a == b


def house_key(provider: str) -> str:
    """Hail's own key for a Cartesia or ElevenLabs voice ("" when unset)."""
    if provider == "cartesia":
        return settings.cartesia_api_key
    return settings.eleven_api_key if provider == "elevenlabs" else ""


def house_default_voice(provider: str) -> str | None:
    """Hail's configured voice for ``provider``."""
    if provider in TTS_PRESET_MODELS:
        return tts_preset(provider)[0] or None
    if provider == "cartesia":
        return settings.cartesia_voice_id or None
    if provider == "elevenlabs":
        return settings.elevenlabs_voice_id or None
    return None


class PlaybackUnavailable(ValueError):
    """A saved line cannot play: the message says why, for the console."""


def playback_voices(
    row_provider: str | None,
    row_params: dict | None,
    row_has_own_key: bool,
    voice_id: str | None,
    voice_provider: str | None,
    language: str,
    *,
    row_fallback_enabled: bool = False,
) -> list[tuple[str, str]]:
    """The voices a call would try first, in order, as (provider, voice).

    Matches the voicebot's ``build_tts`` on Hail's keys: the saved voice
    leads; with none, Charon where Gemini speaks the language, else the
    language's first approved voice; Hail's default voices follow. A
    workspace voice on its own key is not played (it would spend that key),
    unless its provider cannot speak the language and fallback is on: then
    the call speaks Hail's voices, and so does playback.
    """
    allowed = tts_providers_for(language)
    if row_provider is not None and row_has_own_key:
        if not (row_fallback_enabled and row_provider not in allowed):
            raise PlaybackUnavailable(
                "Playback is not available for a voice on your own provider key."
            )
        # Its provider cannot speak the language and fallback is on: the call
        # speaks Hail's voices, and so does playback. Like build_tts, one of
        # Hail's own voices goes to its own provider.
        row_provider, row_params = None, None
        voice_provider = configured_house_voice_provider(voice_id) or voice_provider
    voice_provider = voice_provider or default_voice_owner(voice_id)
    if row_provider is not None and not voice_id:
        voice_id = (row_params or {}).get("voice_id") or house_default_voice(
            row_provider
        )
        voice_provider = row_provider if voice_id else None

    def speaks(provider: str) -> bool:
        if provider not in allowed:
            return False
        if provider in TTS_PRESET_MODELS:
            return tts_preset_configured(provider)
        return bool(house_key(provider))

    voices: list[tuple[str, str]] = []

    def add(provider: str, voice: str | None) -> None:
        if voice and speaks(provider) and (provider, voice) not in voices:
            voices.append((provider, voice))

    legacy = ("cartesia", "elevenlabs")
    backups: tuple[str, ...] = (*legacy, *TTS_PRESET_MODELS)
    if voice_id:
        # A chosen voice leads and Hail's default voices back it up, as in
        # build_tts: Charon and the approved voice do not jump ahead of them.
        if voice_provider:
            add(voice_provider, voice_id)
        else:
            # A voice with no known provider goes to Cartesia, then ElevenLabs.
            add("cartesia", voice_id)
            add("elevenlabs", voice_id)
            backups = (*TTS_PRESET_MODELS, *legacy)
    else:
        # Charon leads where Gemini speaks the language, with the language's
        # first approved voice as its first backup; without Gemini, the
        # approved voice leads.
        first = next(
            (
                v
                for v in approved_voices(language)
                if v.provider in allowed and house_key(v.provider)
            ),
            None,
        )
        add("gemini", house_default_voice("gemini"))
        if first is not None:
            add(first.provider, first.voice_id)
    for provider in backups:
        if voice_id and provider == voice_provider and provider in TTS_PRESET_MODELS:
            # The call's preset instance already speaks the chosen voice.
            continue
        add(provider, house_default_voice(provider))
    if not voices:
        raise PlaybackUnavailable("No voice is available for this language.")
    return voices


def default_voice_owner(voice_id: str | None) -> str | None:
    """The preset provider whose saved default voice this is. No network."""
    if not isinstance(voice_id, str) or not voice_id:
        return None
    return next(
        (
            provider
            for provider in TTS_PRESET_MODELS
            if _same_voice(provider, voice_id, tts_preset(provider)[0])
        ),
        None,
    )


async def preset_voice_owner(voice_id: str | None, *, timeout: float = 10.0):
    """The preset provider that has ``voice_id``, or None when none is known."""
    if not isinstance(voice_id, str) or not voice_id:
        return None
    for provider in TTS_PRESET_MODELS:
        if _same_voice(provider, voice_id, tts_preset(provider)[0]):
            return provider
    listed = await asyncio.gather(
        *(preset_voices(p, timeout=timeout) for p in TTS_PRESET_MODELS)
    )
    for provider, rows in zip(TTS_PRESET_MODELS, listed, strict=True):
        if any(_same_voice(provider, voice_id, row["id"]) for row in rows):
            return provider
    return None


class VoiceNeedsOwnKey(ValueError):
    """A voice outside Hail's voices, saved without the workspace's own key."""


async def _picker_provider(voice_id: str, language: str) -> str | None:
    """The provider of this voice in Hail's Cartesia and ElevenLabs picker."""
    if not (settings.cartesia_api_key or settings.eleven_api_key):
        return None
    try:
        catalogue = await voice_catalogue(language)
    except ValueError:
        return None
    return next(
        (v["provider"] for v in catalogue["voices"] if v["id"] == voice_id), None
    )


async def is_hail_voice(
    provider: str | None, voice_id: str, language: str
) -> bool | None:
    """Whether Hail offers this voice: True, False, or None when unknown.

    Hail offers each preset provider's default and listed voices, and the
    Cartesia and ElevenLabs voices its picker shows. None means a list or the
    picker could not load, or Hail has no key to compare with.
    """
    if provider in TTS_PRESET_MODELS:
        if _same_voice(provider, voice_id, tts_preset(provider)[0]):
            return True
        if not _list_key(provider):
            # Without a list, Hail offers only this provider's default voice.
            return False
        rows = await preset_voices(provider)
        if provider not in _preset_lists:
            return None
        return any(_same_voice(provider, voice_id, row["id"]) for row in rows)
    providers = (provider,) if provider else ("cartesia", "elevenlabs")
    defaults = {
        "cartesia": settings.cartesia_voice_id,
        "elevenlabs": settings.elevenlabs_voice_id,
    }
    if any(voice_id == defaults.get(p) for p in providers) or any(
        # Hail offers an approved voice only where it holds that key.
        voice_id in approved_voice_ids(p)
        and (settings.cartesia_api_key if p == "cartesia" else settings.eleven_api_key)
        for p in providers
    ):
        return True
    if not (settings.cartesia_api_key or settings.eleven_api_key):
        return None
    try:
        catalogue = await voice_catalogue(language)
    except ValueError:
        return None
    if any(
        voice["id"] == voice_id and provider in (None, voice["provider"])
        for voice in catalogue["voices"]
    ):
        return True
    if catalogue["partial"]:
        return None
    if provider is None and any(
        _list_key(p) and p not in _preset_lists for p in TTS_PRESET_MODELS
    ):
        return None
    return False


async def voice_speaks(
    voice_id: str, provider: str | None, language: str, saved_language: str
) -> bool | None:
    """Whether Hail's voice list for ``language`` has this voice.

    True: the list has it, or it is a voice of a preset provider the list
    marks ``multilingual`` (one preset voice speaks every language its
    provider supports). An accent voice (``ACCENTS``) is made for its own
    language only, as the list marks it. False: it is one of Hail's voices
    (checked against ``saved_language``, the language it was chosen for) and
    the list does not have it, or the lists could not tell. None: it is not
    one of Hail's voices (a voice on the workspace's own key), so the list
    cannot tell.
    """
    provider = provider or default_voice_owner(voice_id)
    accent = next(
        (
            a
            for a in ACCENTS
            for v in a.voices
            if provider in (None, v.provider)
            and _same_voice(v.provider, v.voice_id, voice_id)
        ),
        None,
    )
    if accent is not None:
        return accent.language == language
    catalogue = await voice_catalogue(language, include_direct=True)
    for voice in catalogue["voices"]:
        if provider not in (None, voice["provider"]):
            continue
        if _same_voice(voice["provider"], voice["id"], voice_id):
            return True
        if (
            voice.get("multilingual")
            and voice["provider"] == provider
            and await is_preset_voice(provider, voice_id)
        ):
            return True
    if catalogue["partial"]:
        return False
    offered = await is_hail_voice(provider, voice_id, saved_language)
    return None if offered is False else False


async def with_voice_provider(
    voice_config: VoiceConfig,
    saved: Mapping[str, Any] | None = None,
    *,
    own_key_provider: str | None = None,
) -> VoiceConfig:
    """Save the voice's provider next to it, so a call never has to find it.

    Runs when an agent or a call is saved. An ID no provider list knows stays
    without a provider: calls give it to Hail's voices in order, which switch
    when one cannot speak it. A list that cannot load never blocks a save.
    ``saved`` is the config being replaced. Clients that edit it (MCP, CLI,
    console) send its old provider with a new voice: that provider is found
    again, so it never sticks to another provider's voice.

    A new voice that Hail does not offer needs the workspace's own key
    (``own_key_provider``, the provider of its active speech key), or the
    save is refused with ``VoiceNeedsOwnKey``.
    """
    voice_id = voice_config.voice_id
    if not voice_id:
        return voice_config
    saved = saved if isinstance(saved, Mapping) else {}
    same_voice = voice_id == saved.get("voice_id")
    sent = voice_config.voice_provider
    if same_voice and saved.get("voice_provider") is None:
        # An older save has no provider: one named now is not trusted
        # unchecked, so the voice stays as it was saved.
        sent = None
    # The saved voice resent with another provider is a new choice.
    unchanged = same_voice and sent in (None, saved.get("voice_provider"))
    carried = not unchanged and sent == saved.get("voice_provider")
    provider = sent
    if sent is None or carried:
        provider = await preset_voice_owner(
            voice_id
        ) or configured_house_voice_provider(voice_id)
        # No list names this provider's voices, or its list has not loaded.
        unlisted = sent not in _LISTED_PROVIDERS or (
            _list_key(sent) and sent not in _preset_lists
        )
        if provider is None and carried and sent is not None and unlisted:
            # No list can say the voice is not this provider's own. Hail's
            # picker can: a voice it shows takes the picker's provider.
            # Otherwise keep the provider the client sent.
            provider = (
                await _picker_provider(voice_id, voice_config.language or "en") or sent
            )
    if unchanged:
        provider = provider or saved.get("voice_provider")
    elif not (own_key_provider and provider in (None, own_key_provider)):
        offered = await is_hail_voice(provider, voice_id, voice_config.language or "en")
        if offered is False:
            raise VoiceNeedsOwnKey(
                "This voice is not one of Hail's voices. Choose one of Hail's "
                "voices, or add your own key for its voice provider."
            )
    return voice_config.model_copy(update={"voice_provider": provider})


async def is_preset_voice(provider: str, voice_id: str) -> bool:
    if _same_voice(provider, voice_id, tts_preset(provider)[0]):
        return True
    rows = await preset_voices(provider)
    return any(_same_voice(provider, voice_id, row["id"]) for row in rows)


def _voice_label(voice_id: str) -> str:
    return voice_id.removeprefix("aai-").replace("-", " ").title()


async def _preset_choice(provider: str, language: str) -> dict | None:
    if provider not in SUPPORTED_LANGUAGES[language].tts:
        return None
    if not await preset_credentials_available(provider):
        return None
    default = tts_preset(provider)[0]
    rows = await preset_voices(provider)
    # Each preset offers its saved default voice in every language it speaks:
    # Charon for Gemini, which speaks them all.
    saved = next(
        (row for row in rows if _same_voice(provider, row["id"], default)), None
    )
    voice = {**(saved or {}), "id": default}
    return {
        "provider": provider,
        "model": TTS_PRESET_MODELS[provider],
        "id": voice["id"],
        "name": voice.get("name") or _voice_label(default),
        "gender": voice.get("gender") or "",
        "language": language,
        "description": "",
        "accent": None,
        # One preset voice speaks every language its provider supports.
        "multilingual": True,
    }


async def preset_credentials_available(provider: str) -> bool:
    if provider == "gemini":
        return await google_cloud.available()
    return tts_preset_configured(provider)


async def synthesize_preset(
    client: httpx.AsyncClient,
    provider: str,
    voice: str,
    text: str,
    *,
    language: str = "en",
    api_key: str | None = None,
) -> bytes:
    """Fetch PCM for short signed previews and the explicit Test key action."""
    key = tts_preset(provider)[1] if api_key is None else api_key
    if provider == "gemini":
        model = TTS_PRESET_MODELS[provider]
        audio_format = {"audio": {"mimeType": "AUDIO_L16"}}
        use_vertex = api_key is None
        if use_vertex:
            # Hail's own voice: Vertex AI, as Hail's Google Cloud service account.
            try:
                url = google_cloud.vertex_model_url(
                    model, "generateContent", google_cloud.location()
                )
                headers = await google_cloud.auth_headers(url)
            except (google_cloud.GoogleCloudUnavailable, ValueError) as exc:
                raise ValueError(
                    "Google Cloud speech credentials are unavailable."
                ) from exc
        else:
            # A workspace's own Gemini API key.
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            headers = {"x-goog-api-key": key}
        response = await client.post(
            url,
            headers=headers,
            json={
                "contents": [{"role": "user", "parts": [{"text": text}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "responseFormat": [audio_format] if use_vertex else audio_format,
                    "speechConfig": {"voiceConfig": {"voice": voice}},
                },
            },
        )
        response.raise_for_status()
        return b"".join(
            base64.b64decode(inline["data"], validate=True)
            for candidate in response.json().get("candidates", [])
            for part in candidate.get("content", {}).get("parts", [])
            if (inline := part.get("inlineData")) and inline.get("data")
        )

    headers = {"Authorization": f"Bearer {key}"}
    if provider == "xai":
        response = await client.post(
            "https://api.x.ai/v1/tts",
            headers=headers,
            json={
                "text": text,
                "voice_id": voice,
                "language": xai_language(language),
                "output_format": {"codec": "pcm", "sample_rate": SAMPLE_RATE},
            },
        )
    else:
        response = await client.post(
            "https://tts.us.assemblyai.com/v1/openai/audio/speech",
            headers=headers,
            json={
                "input": text,
                "voice": voice,
                "model": TTS_PRESET_MODELS[provider],
                "language": language,
                "response_format": "pcm",
                "sample_rate": SAMPLE_RATE,
            },
        )
    response.raise_for_status()
    return response.content


# A provider voice id is a plain token, the same rule as Hail's saved voice
# ids (config, approved voices, the sample route). Anything else (a path, a
# query) never reaches a provider URL built with a Hail key.
_PLAIN_VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
CARTESIA_VOICES_URL = "https://api.cartesia.ai/voices"
ELEVENLABS_VOICES_URL = "https://api.elevenlabs.io/v1/voices"
ELEVENLABS_SPEECH_URL = "https://api.elevenlabs.io/v1/text-to-speech"
ELEVENLABS_MODELS_URL = "https://api.elevenlabs.io/v1/models"


def _headers(provider: str, key: str) -> dict[str, str]:
    """Request headers for Cartesia or ElevenLabs with ``key``."""
    if provider == "cartesia":
        return {"Authorization": f"Bearer {key}", "Cartesia-Version": HEADERS_VERSION}
    return {"xi-api-key": key}


def plain_voice_id(voice_id: object) -> str | None:
    """``voice_id`` when it is a plain provider voice id, else None."""
    if isinstance(voice_id, str) and _PLAIN_VOICE_ID.fullmatch(voice_id):
        return voice_id
    return None


def voice_url_segment(voice_id: object) -> str | None:
    """``voice_id`` ready for a provider URL path, or None when it is not a
    plain voice id. Validate before provider lookups, then encode."""
    plain = plain_voice_id(voice_id)
    return None if plain is None else quote(plain, safe="")


async def validate_voice_language(
    provider: str, voice_id: str, model: str, key: str, language: str
) -> None:
    """Verify an explicit picker save with the key/model that will actually run.

    Private BYO voices can be retained if their metadata confirms support.
    Advanced provider editing remains available without this picker check.
    """
    segment = voice_url_segment(voice_id)
    if not key or segment is None:
        raise ValueError(
            "Voice support could not be verified. Choose a suggested voice or update Advanced."
        )
    async with httpx.AsyncClient(timeout=15, headers=_headers(provider, key)) as client:
        if provider == "cartesia":
            response = await client.get(join_url(CARTESIA_VOICES_URL, segment))
            response.raise_for_status()
            choices = cartesia_choices(
                [response.json()], language, model, allow_private=True
            )
        elif provider == "elevenlabs":
            response = await client.get(join_url(ELEVENLABS_VOICES_URL, segment))
            response.raise_for_status()
            models = await client.get(ELEVENLABS_MODELS_URL)
            models.raise_for_status()
            choices = elevenlabs_choices(
                [response.json()], models.json(), language, model, allow_private=True
            )
        else:
            choices = []
    if not choices:
        raise ValueError(
            "This voice's support for the language and model could not be verified. Choose a suggested voice or update Advanced."
        )


async def voice_found(provider: str, voice_id: str, key: str) -> bool:
    """Whether ``provider`` (Cartesia or ElevenLabs) has ``voice_id`` for this key.

    False for an id that is not a plain voice id, and for the provider's own
    "no such voice" answer: 404 at Cartesia, 400 with status
    ``voice_not_found`` at ElevenLabs (both seen on 2026-12-02). Any other
    failure raises ``httpx.HTTPError``: no answer.
    """
    segment = voice_url_segment(voice_id)
    if segment is None:
        return False
    base = CARTESIA_VOICES_URL if provider == "cartesia" else ELEVENLABS_VOICES_URL
    async with httpx.AsyncClient(timeout=15, headers=_headers(provider, key)) as c:
        response = await c.get(join_url(base, segment))
    if response.status_code == 404:
        return False
    if response.status_code == 400 and provider == "elevenlabs":
        try:
            detail = response.json().get("detail") or {}
        except (ValueError, AttributeError):
            detail = {}
        if isinstance(detail, dict) and "voice_not_found" in (
            detail.get("status"),
            detail.get("code"),
        ):
            return False
    response.raise_for_status()
    return True


async def elevenlabs_model_languages(model: str, key: str) -> frozenset[str] | None:
    """Hail language codes ElevenLabs ``model`` speaks, or None when the model
    is not listed or its capability is not stated. Raises ``httpx.HTTPError``
    when the provider does not answer, ``ValueError`` when its answer is not a
    model list. The list is kept 15 minutes per key."""
    fingerprint = hashlib.sha256(key.encode()).hexdigest()
    cached = _model_cache.get(fingerprint)
    if cached and time.monotonic() - cached[0] < 900:
        rows = cached[1]
    else:
        async with httpx.AsyncClient(
            timeout=15, headers=_headers("elevenlabs", key)
        ) as c:
            response = await c.get(ELEVENLABS_MODELS_URL)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Invalid model catalogue")
        _model_cache.pop(fingerprint, None)  # a refreshed entry moves to the end
        _model_cache[fingerprint] = (time.monotonic(), rows)
        if len(_model_cache) > 256:  # one small list per workspace key
            del _model_cache[next(iter(_model_cache))]
    row = next(
        (r for r in rows if isinstance(r, dict) and r.get("model_id") == model), None
    )
    if row is None or row.get("can_do_text_to_speech") is None:
        return None
    if row.get("can_do_text_to_speech") is not True:
        return frozenset()
    codes = {
        lang.get("language_id")
        for lang in row.get("languages") or []
        if isinstance(lang, dict)
    }
    return frozenset(c for c in SUPPORTED_LANGUAGES if elevenlabs_language(c) in codes)
