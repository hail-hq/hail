"""Live provider-key validation: capability probe + tri-state result.

Triggered only by the explicit internal ``/validate`` route (the console
TEST KEY button); PUT is a pure store. For TTS/STT we probe the actual
capability endpoint with deliberately-invalid params so the key's real
permission is exercised WITHOUT running (or billing) the operation — a
key scoped for the wrong permission (common with ElevenLabs/Cartesia/
Deepgram granular keys) is caught here rather than at call time. LLM
providers keep an auth probe (GET /models): capability probes for them
are designed but unverified pending test keys — a KNOWN GAP.

Result is tri-state: 'valid' | 'invalid' | 'indeterminate'. A transient
429/5xx/network is 'indeterminate' ("couldn't verify"), never 'invalid'.

Adding a provider (this does NOT auto-scale — each needs a hand-written,
verified probe):

1. Add it to the params model for its layer in ``provider_config.py``.
2. Add a ``_probe_for`` branch here. Prefer a ``capability`` probe (call the
   real endpoint with deliberately-bad params so nothing runs/bills); fall
   back to an ``auth`` probe (a cheap authenticated GET) if the provider has
   no safe capability probe. The presets synthesize one fixed word for Test key.
3. EMPIRICALLY VERIFY the ordering before trusting a capability probe: a bad
   key must return 401/403, and a valid key with bad params must return one
   post-auth 4xx. Record that answer as the probe's ``proof`` (status and the
   provider's error code): only it proves the key. Any other 4xx is
   indeterminate, with the provider's code in the message. A capability probe
   without ``proof`` never says valid on a 4xx. If auth is NOT checked before
   params, use ``auth`` mode instead.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Literal

import httpx
from hailhq.core.config import settings
from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.core.provider_config import TTS_PRESET_MODELS, provider_cipher, tts_preset
from hailhq.core.url_guard import UnsafeUrlError, assert_public_https_url
from hailhq.core.urls import join_url
from hailhq.core.voice_catalog import (
    is_hail_voice,
    is_preset_voice,
    preset_credentials_available,
    synthesize_preset,
    validate_voice_language,
)

ValidationStatus = Literal["valid", "invalid", "indeterminate"]

_TIMEOUT = httpx.Timeout(10.0)
_CARTESIA_VERSION = "2024-06-10"
_ANTHROPIC_VERSION = "2023-06-01"

# Sentinels: obviously-invalid ids so TTS providers 404 before synthesizing.
_SENTINEL_VOICE = "00000000000000000000000000000000"
_SENTINEL_VOICE_UUID = "00000000-0000-0000-0000-000000000000"


@dataclasses.dataclass(frozen=True)
class _Probe:
    method: str
    url: str
    headers: dict[str, str]
    json_body: dict | None
    mode: Literal["auth", "capability"]
    # The answer that proves the key in a capability probe: an HTTP status and,
    # when the provider sends one, its error code. Any other 4xx means the key
    # could not run the request (an account or key problem a provider can
    # report as a 400), so it is not valid. Checked live 2026-12-13 with a
    # working and a bad key: the bad key got 401 from each provider.
    proof: tuple[int, str] | None = None
    # The provider answers errors in plain text, "<Code>: <message>".
    text_codes: bool = False


def _probe_for(provider: str, api_key: str, params: dict) -> _Probe | None:
    if provider == "openai-compatible":
        base_url = params.get("base_url") or ""
        if not base_url:
            return None
        try:
            base_url = assert_public_https_url(base_url)
        except UnsafeUrlError:
            return None
        return _Probe(
            "GET",
            join_url(base_url, "models"),
            {"Authorization": f"Bearer {api_key}"},
            None,
            "auth",
        )
    if provider == "anthropic":
        return _Probe(
            "GET",
            "https://api.anthropic.com/v1/models",
            {"x-api-key": api_key, "anthropic-version": _ANTHROPIC_VERSION},
            None,
            "auth",
        )
    if provider == "google":
        return _Probe(
            "GET",
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}",
            {},
            None,
            "auth",
        )
    if provider == "elevenlabs":
        return _Probe(
            "POST",
            f"https://api.elevenlabs.io/v1/text-to-speech/{_SENTINEL_VOICE}",
            {"xi-api-key": api_key},
            {"text": ".", "model_id": "eleven_multilingual_v2"},
            "capability",
            # Whatever the model: the voice is looked up first.
            proof=(404, "voice_not_found"),
        )
    if provider == "cartesia":
        return _Probe(
            "POST",
            "https://api.cartesia.ai/tts/bytes",
            {"X-API-Key": api_key, "Cartesia-Version": _CARTESIA_VERSION},
            {
                "model_id": "sonic-3.6",
                # A word, not punctuation: Cartesia checks the transcript
                # before the voice, and only the voice lookup proves the key.
                "transcript": "a",
                "voice": {"mode": "id", "id": _SENTINEL_VOICE_UUID},
                "output_format": {
                    "container": "raw",
                    "encoding": "pcm_s16le",
                    "sample_rate": 8000,
                },
            },
            "capability",
            # Plain-text body: "Voice not found: The requested voice was not
            # found."
            proof=(404, "Voice not found"),
            text_codes=True,
        )
    if provider == "deepgram":
        return _Probe(
            "POST",
            "https://api.deepgram.com/v1/listen",
            {"Authorization": f"Token {api_key}"},
            {},
            "capability",
            # No audio and no url: rejected after the key is checked.
            proof=(400, "PAYLOAD_ERROR"),
        )
    if provider == "speechmatics":
        # Auth probe: the batch jobs listing is a cheap authenticated GET;
        # 200 proves the key, 401/403 disproves it.
        return _Probe(
            "GET",
            "https://asr.api.speechmatics.com/v2/jobs",
            {"Authorization": f"Bearer {api_key}"},
            None,
            "auth",
        )
    return None


# Error types that say the key cannot run the request: a bad key, a key
# without the permission, or an account that cannot pay for it. ElevenLabs
# names them in ``detail.type``.
# https://elevenlabs.io/docs/eleven-api/resources/errors
_KEY_ERROR_TYPES = frozenset(
    {"authentication_error", "authorization_error", "payment_required"}
)


def _error_body(resp: httpx.Response) -> dict:
    """The provider's JSON error object, or {} when there is none.

    ElevenLabs nests it in ``detail``; Deepgram sends it at the top level.
    """
    try:
        body = resp.json()
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    detail = body.get("detail")
    return detail if isinstance(detail, dict) else body


def _error_code(error: dict, text: str = "") -> str | None:
    # ``status`` is ElevenLabs' older name for ``code``; ``err_code`` is
    # Deepgram's. Cartesia answers in plain text: "<Code>: <message>".
    for key in ("code", "status", "err_code"):
        value = error.get(key)
        if isinstance(value, str) and value:
            return value
    head, sep, _ = text.partition(":")
    head = head.strip()
    # A short one-line code, never an HTML or proxy error page.
    if (
        error
        or not sep
        or not 0 < len(head) <= 40
        or not head.replace(" ", "").isalnum()
    ):
        return None
    return head


def _is_key_error(status: int, error: dict) -> bool:
    kind = error.get("type")
    return status in (401, 402, 403) or (
        isinstance(kind, str) and kind in _KEY_ERROR_TYPES
    )


def _classify(
    mode: str,
    status: int,
    error: dict | None = None,
    proof: tuple[int, str] | None = None,
    text: str = "",
) -> ValidationStatus:
    error = error or {}
    if _is_key_error(status, error):
        return "invalid"
    if status in (200, 206) or (mode == "capability" and 200 <= status < 300):
        return "valid"
    if mode == "auth" or status == 429 or not 400 <= status < 500 or proof is None:
        # A redirect, a rate limit or a server error proves nothing; neither
        # does a capability probe nobody checked against the provider.
        return "indeterminate"
    if (status, _error_code(error, text)) == proof:
        return "valid"
    # Not the answer every working key gets. It can be the key or account,
    # or a probe the provider no longer answers the same way, so it proves
    # neither: the message names the provider's code.
    return "indeterminate"


async def validate_tts_options(
    provider: str, params: dict, api_key: str | None, *, has_stored_key: bool
) -> None:
    model = TTS_PRESET_MODELS.get(provider)
    if model is None:
        return
    if api_key is not None and not api_key.strip():
        raise ValueError("Enter an API key.")
    has_workspace_key = api_key is not None or has_stored_key
    if params.get("model") not in (None, model):
        raise ValueError(f"{provider} speech uses {model}.")
    if not has_workspace_key and not await preset_credentials_available(provider):
        raise ValueError(f"No Hail credentials are available for {provider} speech.")


def require_hail_model(
    provider: str,
    params: dict,
    api_key: str | None,
    stored_key: str | None,
    *,
    saved_model: str | None = None,
) -> None:
    """On Hail's key, a Cartesia or ElevenLabs row speaks Hail's model.

    The row's saved model passes unchanged: clients resend a row's params with
    a new voice or language, and calls on Hail's key ignore it anyway.
    """
    if api_key is not None or stored_key is not None:
        return
    house = {
        "cartesia": settings.cartesia_model,
        "elevenlabs": settings.elevenlabs_model,
    }.get(provider)
    if params.get("model") not in (None, "", house, saved_model):
        raise ValueError(
            "Calls on Hail's key use Hail's model. Add your own key to choose "
            "another model."
        )


async def require_hail_voice(
    provider: str,
    params: dict,
    api_key: str | None,
    stored_key: str | None,
    *,
    saved_voice_id: str | None,
) -> None:
    """Without the workspace's own key, a speech row saves only Hail's voices.

    The voice must be one of Hail's voices in some language the provider
    speaks, whatever the row's language: a later language change keeps the
    saved voice without a new check, so the check does not depend on it.
    """
    voice = params.get("voice_id")
    if api_key is not None or stored_key is not None:
        return
    if voice in (None, "", saved_voice_id):
        return
    language = params.get("language")
    codes = [c for c in SUPPORTED_LANGUAGES if provider in SUPPORTED_LANGUAGES[c].tts]
    # The row's own language first: it is the one most likely to list it.
    codes.sort(key=lambda code: code != language)
    for code in codes:
        if await is_hail_voice(provider, voice, code) is not False:
            return
    raise ValueError(
        "This voice is not one of Hail's voices. Choose one of Hail's "
        "voices, or add your own key for its voice provider."
    )


async def validate_tts_voice_selection(
    provider: str,
    params: dict,
    api_key: str | None,
    stored_key: str | None,
    *,
    saved_voice_id: str | None,
) -> None:
    if provider in TTS_PRESET_MODELS:
        voice = params.get("voice_id")
        if voice in (None, "", saved_voice_id):
            return
        if not isinstance(voice, str) or not await is_preset_voice(provider, voice):
            raise ValueError("Choose a suggested voice or update Advanced.")
        return

    await require_hail_voice(
        provider, params, api_key, stored_key, saved_voice_id=saved_voice_id
    )
    # Calls on Hail's key speak Hail's model, whatever model the row saved.
    own_key = api_key is not None or stored_key is not None
    if api_key is None and stored_key is not None:
        api_key = provider_cipher().decrypt(stored_key)
    if provider == "cartesia":
        key = settings.cartesia_api_key
        model = settings.cartesia_model
        voice = settings.cartesia_voice_id
    else:
        key = settings.eleven_api_key
        model = settings.elevenlabs_model
        voice = settings.elevenlabs_voice_id
    await validate_voice_language(
        provider,
        params.get("voice_id") or voice,
        (params.get("model") or model) if own_key else model,
        key if api_key is None else api_key,
        params["language"],
    )


async def validate_provider_key(
    layer: str,
    provider: str,
    api_key: str,
    params: dict,
    client: httpx.AsyncClient | None = None,
) -> tuple[ValidationStatus, str]:
    """Return (status, message). Never raises on provider/network failure."""
    if layer == "tts" and provider in TTS_PRESET_MODELS:
        if client is not None:
            return await _validate_preset_key(provider, api_key, params, client)
        async with httpx.AsyncClient(timeout=_TIMEOUT) as speech_client:
            return await _validate_preset_key(provider, api_key, params, speech_client)
    probe = await asyncio.to_thread(_probe_for, provider, api_key, params)
    if probe is None:
        if provider == "openai-compatible" and params.get("base_url"):
            return "invalid", "base_url is not a permitted public https endpoint"
        return "invalid", f"unknown provider '{provider}' for layer '{layer}'"

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=_TIMEOUT)
    try:
        resp = await client.request(
            probe.method, probe.url, headers=probe.headers, json=probe.json_body
        )
    except httpx.HTTPError as exc:
        return (
            "indeterminate",
            f"couldn't reach {provider} ({exc.__class__.__name__}) — try again",
        )
    finally:
        if owns_client:
            await client.aclose()

    error = _error_body(resp)
    text = resp.text[:200] if probe.text_codes else ""
    status = _classify(probe.mode, resp.status_code, error, probe.proof, text)
    if status == "valid":
        return status, "ok"
    code = _error_code(error, text)
    reason = f"HTTP {resp.status_code}" + (f", {code}" if code else "")
    if status == "invalid":
        return status, f"{provider} rejected the key ({reason})"
    if (
        probe.proof is not None
        and 400 <= resp.status_code < 500
        and resp.status_code not in (408, 429)
    ):
        return status, (
            f"{provider} did not run a test request with this key ({reason})."
            f" Check the key's permissions and your {provider} account."
        )
    return status, f"couldn't verify with {provider} ({reason}) — try again"


async def _validate_preset_key(
    provider: str, api_key: str, params: dict, client: httpx.AsyncClient
) -> tuple[ValidationStatus, str]:
    # The explicit Test key action synthesizes one fixed word. Authentication
    # alone cannot prove the project can use the selected speech model.
    try:
        await validate_tts_options(provider, params, api_key, has_stored_key=False)
        if provider == "gemini" and (params.get("project") or params.get("location")):
            return "invalid", "Use a Gemini API key for workspace speech."
        voice = params.get("voice_id") or tts_preset(provider)[0]
        if await synthesize_preset(client, provider, voice, "Hello.", api_key=api_key):
            return "valid", "ok"
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (400, 401, 403, 404, 422):
            return (
                "invalid",
                f"{provider} rejected the speech configuration (HTTP {status})",
            )
        return (
            "indeterminate",
            f"couldn't verify with {provider} (HTTP {status}) — try again",
        )
    except httpx.HTTPError:
        return "indeterminate", f"couldn't reach {provider} — try again"
    except ValueError as exc:
        return "invalid", str(exc)
    return "indeterminate", "The provider did not return test audio. Try again."
