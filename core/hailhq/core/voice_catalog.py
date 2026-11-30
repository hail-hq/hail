"""Provider catalogue discovery and a small, language-aware listening list.

No editorial voice IDs or description-keyword rankings. Walk all catalogue
pages, normalize verified language/accent data, then apply optional operator
preferences and deterministic metadata diversity. Availability is not a quality
score. See docs/voice-shortlists.md for sources and selection policy.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import defaultdict
from urllib.parse import quote

import httpx
from hailhq.core.config import settings
from hailhq.core.house_voices import house_cartesia_voice, house_voice_language
from hailhq.core.languages import (
    CARTESIA_MODEL_LANGUAGES,
    SUPPORTED_LANGUAGES,
    elevenlabs_language,
)
from hailhq.core.urls import join_url

log = logging.getLogger(__name__)
HEADERS_VERSION = "2026-08-14"
_cache: dict[tuple[str, str, str], tuple[float, dict]] = {}
_catalogue_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def language_options() -> list[dict]:
    """The pipeline registry, including languages with no house suggestions."""
    return [
        {"code": code, "name": caps.name}
        for code, caps in sorted(
            SUPPORTED_LANGUAGES.items(), key=lambda row: row[1].name
        )
    ]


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


def cartesia_voice_speaks(row: dict, language: str) -> bool:
    """A Cartesia voice row supports ``language``: an accent for it, or, for
    legacy entries with no accents, that primary language. Additional
    multilingual accents count as support."""
    if _matching_accents(row, language):
        return True
    # The primary language is provider metadata too; legacy entries may
    # have no accents. If accents exist, they must confirm the request.
    return not row.get("accents") and row.get("language") == language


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
        if not cartesia_voice_speaks(row, language):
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
        # Default/premade voices avoid exposing house-account private clones
        # or assuming a shared library voice is accessible on a customer's key.
        if (
            (not allow_private and row.get("category") != "premade")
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
    """Up to three compatible choices; curation, current default, then variety."""

    def identity(voice):
        return voice["provider"], voice["id"]

    available = {identity(v): v for v in choices if v["language"] == language}
    selected: list[dict] = []
    preferred = [
        (p.provider, p.voice_id)
        for p in settings.voice_shortlist_preferences.get(language, [])
    ]
    # Preserve a compatible configured default without pinning any voice ID:
    # the house voice for the language first (house_voices.py), then the
    # configured voice.
    preferred.extend(
        [
            ("cartesia", house_cartesia_voice(language) or ""),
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
        params = {
            "page_size": 100,
            "voice_type": "default",
            "include_total_count": "false",
        }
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
        headers = (
            {"Authorization": f"Bearer {key}", "Cartesia-Version": HEADERS_VERSION}
            if provider == "cartesia"
            else {"xi-api-key": key}
        )
        async with httpx.AsyncClient(timeout=15, headers=headers) as client:
            rows = await _pages(client, provider)
            models = []
            if provider == "elevenlabs":
                response = await client.get("https://api.elevenlabs.io/v1/models")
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


async def voice_catalogue(language: str) -> dict:
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Choose a supported language")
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
    # The voice a call in this language uses when none is chosen.
    house = house_cartesia_voice(language) or settings.cartesia_voice_id
    default = next(
        (v for v in voices if v["provider"] == "cartesia" and v["id"] == house),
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
    return {
        "voices": voices,
        "languages": language_options(),
        "partial": partial,
        "default_voice": (
            {"provider": default["provider"], "id": default["id"]} if default else None
        ),
    }


CARTESIA_VOICES_URL = "https://api.cartesia.ai/voices"
ELEVENLABS_VOICES_URL = "https://api.elevenlabs.io/v1/voices"
ELEVENLABS_SPEECH_URL = "https://api.elevenlabs.io/v1/text-to-speech"

# A provider voice id is a plain token. Anything else (a path, a query) never
# reaches a provider URL built with a Hail key.
_PLAIN_VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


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
    headers = (
        {"Authorization": f"Bearer {key}", "Cartesia-Version": HEADERS_VERSION}
        if provider == "cartesia"
        else {"xi-api-key": key}
    )
    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        if provider == "cartesia":
            response = await client.get(join_url(CARTESIA_VOICES_URL, segment))
            response.raise_for_status()
            choices = cartesia_choices(
                [response.json()], language, model, allow_private=True
            )
        elif provider == "elevenlabs":
            response = await client.get(join_url(ELEVENLABS_VOICES_URL, segment))
            response.raise_for_status()
            models = await client.get("https://api.elevenlabs.io/v1/models")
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


# (voice id, language) -> (when, whether the lookup failed, the voice's own
# language when it cannot speak that language, or None). Voice metadata
# rarely changes, and a call should not wait on the same lookup twice. An
# answer is kept for _FOREIGN_KEEP_SECONDS; a failed lookup for
# _FOREIGN_RETRY_SECONDS, so a slow provider delays one call, not every call.
_foreign_cache: dict[tuple[str, str], tuple[float, bool, str | None]] = {}
_FOREIGN_RETRY_SECONDS = 300.0
_FOREIGN_KEEP_SECONDS = 6 * 3600.0


async def foreign_voice_language(
    voice_id: str, language: str, *, key: str, timeout: float
) -> str | None:
    """The language a Cartesia voice was made for, when it does not support
    ``language`` (see :func:`cartesia_voice_speaks`). None when it supports
    it, or when that is unknown: a missing key, an unknown voice id, a
    timeout or a provider error. Never raises."""
    if (
        not isinstance(language, str)
        or (segment := voice_url_segment(voice_id)) is None
    ):
        return None
    if language in SUPPORTED_LANGUAGES and voice_id == house_cartesia_voice(language):
        return None
    if (own := house_voice_language(voice_id)) is not None:
        return own if own != language else None
    cache_key = (voice_id, language)
    if (cached := _foreign_cache.get(cache_key)) is not None:
        when, failed, result = cached
        keep = _FOREIGN_RETRY_SECONDS if failed else _FOREIGN_KEEP_SECONDS
        if time.monotonic() - when < keep:
            return result
    if not key:
        return None
    headers = {"Authorization": f"Bearer {key}", "Cartesia-Version": HEADERS_VERSION}
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
            response = await asyncio.wait_for(
                client.get(join_url(CARTESIA_VOICES_URL, segment)), timeout
            )
        response.raise_for_status()
        row = response.json()
    except Exception:
        log.warning("voice language lookup failed", exc_info=True)
        _remember(cache_key, None, failed=True)
        return None
    if not isinstance(row, dict):
        _remember(cache_key, None, failed=True)
        return None
    own = row.get("language")
    result = (
        own
        if isinstance(own, str)
        and own in SUPPORTED_LANGUAGES
        and not cartesia_voice_speaks(row, language)
        else None
    )
    _remember(cache_key, result)
    return result


def _remember(
    cache_key: tuple[str, str], result: str | None, *, failed: bool = False
) -> None:
    _foreign_cache[cache_key] = (time.monotonic(), failed, result)
    if len(_foreign_cache) > 256:
        del _foreign_cache[next(iter(_foreign_cache))]
