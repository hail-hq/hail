"""Capability probes + tri-state validation, mocked transport (no live network)."""

from __future__ import annotations

import json

import httpx
import pytest
from hailhq.core.config import settings
from hailhq.core.provider_validation import validate_provider_key

# (provider, layer, params, method, url-substr, header-key, header-val-substr, mode)
PROBES = [
    (
        "openai-compatible",
        "llm",
        {"base_url": "https://api.openai.com/v1"},
        "GET",
        "https://api.openai.com/v1/models",
        "authorization",
        "Bearer ",
        "auth",
    ),
    (
        "anthropic",
        "llm",
        {},
        "GET",
        "https://api.anthropic.com/v1/models",
        "x-api-key",
        "",
        "auth",
    ),
    ("google", "llm", {}, "GET", "generativelanguage.googleapis.com", None, "", "auth"),
    (
        "elevenlabs",
        "tts",
        {},
        "POST",
        "https://api.elevenlabs.io/v1/text-to-speech/",
        "xi-api-key",
        "",
        "capability",
    ),
    (
        "cartesia",
        "tts",
        {},
        "POST",
        "https://api.cartesia.ai/tts/bytes",
        "x-api-key",
        "",
        "capability",
    ),
    (
        "deepgram",
        "stt",
        {},
        "POST",
        "https://api.deepgram.com/v1/listen",
        "authorization",
        "Token ",
        "capability",
    ),
    (
        "speechmatics",
        "stt",
        {},
        "GET",
        "https://asr.api.speechmatics.com/v2/jobs",
        "authorization",
        "Bearer ",
        "auth",
    ),
]


@pytest.mark.parametrize("provider,layer,params,method,url_part,hk,hv,mode", PROBES)
async def test_probe_shape(
    provider, layer, params, method, url_part, hk, hv, mode
) -> None:
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["url"] = str(req.url)
        seen["headers"] = req.headers
        # 200 for auth-mode success, a post-auth 4xx for capability-mode
        # success; ElevenLabs proves a key only with voice_not_found.
        if mode == "auth":
            return httpx.Response(200, json={})
        if provider == "deepgram":
            return httpx.Response(400, json={"err_code": "PAYLOAD_ERROR"})
        if provider == "cartesia":
            return httpx.Response(
                404, text="Voice not found: The requested voice was not found."
            )
        return httpx.Response(404, json={"detail": {"code": "voice_not_found"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    status, _ = await validate_provider_key(
        layer, provider, "KEY123", params, client=client
    )
    assert status == "valid"
    assert seen["method"] == method
    assert url_part in seen["url"]
    if hk:
        assert hk in {k.lower() for k in seen["headers"]}
        assert "KEY123" in seen["headers"][hk]
    else:  # google: key in query string
        assert "KEY123" in seen["url"]


@pytest.mark.parametrize(
    "provider,layer,params,mode", [(p[0], p[1], p[2], p[7]) for p in PROBES]
)
async def test_401_is_invalid(provider, layer, params, mode) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={}))
    )
    status, _msg = await validate_provider_key(
        layer, provider, "bad", params, client=client
    )
    assert status == "invalid"


@pytest.mark.parametrize("code", [429, 500, 503])
async def test_5xx_and_429_are_indeterminate_capability(code) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(code, json={}))
    )
    status, _msg = await validate_provider_key(
        "tts", "elevenlabs", "k", {}, client=client
    )
    assert status == "indeterminate"


async def test_auth_mode_404_is_indeterminate_not_valid() -> None:
    # A 404 on GET /models likely means a wrong base_url, not a good key.
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={}))
    )
    status, _ = await validate_provider_key(
        "llm",
        "openai-compatible",
        "k",
        {"base_url": "https://api.openai.com/v1"},
        client=client,
    )
    assert status == "indeterminate"


async def test_deepgram_payload_error_proves_the_key() -> None:
    # deepgram empty-body → 400 PAYLOAD_ERROR after auth → key is usable.
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(400, json={"err_code": "PAYLOAD_ERROR"})
        )
    )
    status, _ = await validate_provider_key("stt", "deepgram", "k", {}, client=client)
    assert status == "valid"


async def test_deepgram_other_400_is_not_proof() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(400, json={"err_code": "SOMETHING_ELSE"})
        )
    )
    status, message = await validate_provider_key(
        "stt", "deepgram", "k", {}, client=client
    )
    assert status == "indeterminate"
    assert "SOMETHING_ELSE" in message


async def test_cartesia_proof_is_voice_not_found_only() -> None:
    def respond(status, text):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(status, text=text))
        )

    voice = "Voice not found: The requested voice was not found."
    ok, _ = await validate_provider_key(
        "tts", "cartesia", "k", {}, client=respond(404, voice)
    )
    route, _ = await validate_provider_key(
        "tts", "cartesia", "k", {}, client=respond(404, "Not Found")
    )
    model, message = await validate_provider_key(
        "tts", "cartesia", "k", {}, client=respond(400, "Invalid model: unknown")
    )
    assert (ok, route, model) == ("valid", "indeterminate", "indeterminate")
    assert "Invalid model" in message


async def test_capability_mode_3xx_is_indeterminate() -> None:
    # A redirect proves neither auth nor capability — not a valid key.
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(302, json={}))
    )
    status, _ = await validate_provider_key("tts", "elevenlabs", "k", {}, client=client)
    assert status == "indeterminate"


async def test_network_error_is_indeterminate() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=req)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    status, _ = await validate_provider_key("tts", "cartesia", "k", {}, client=client)
    assert status == "indeterminate"


async def test_unknown_provider_invalid() -> None:
    status, msg = await validate_provider_key("llm", "grok", "k", {})
    assert status == "invalid"
    assert "unknown" in msg.lower()


async def test_openai_bad_base_url_invalid() -> None:
    status, _msg = await validate_provider_key(
        "llm", "openai-compatible", "k", {"base_url": "http://169.254.169.254/v1"}
    )
    assert status == "invalid"


async def test_elevenlabs_body_never_uses_a_real_voice() -> None:
    # Guard against a future edit that plugs the stored voice_id into the probe
    # (a real voice → synthesis → billing). The probe voice must be a sentinel.
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        return httpx.Response(404, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await validate_provider_key(
        "tts", "elevenlabs", "k", {"voice_id": "real-voice-xyz"}, client=client
    )
    assert "real-voice-xyz" not in seen["url"]


async def test_cartesia_body_never_uses_a_real_voice() -> None:
    # Cartesia's voice id rides in the JSON body (voice.id), not the URL — the
    # exact spot a future edit might plug in a stored voice_id → synthesis →
    # billing. The probe body must carry the sentinel uuid, never the real id.
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["body"] = req.content.decode()
        return httpx.Response(404, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await validate_provider_key(
        "tts", "cartesia", "k", {"voice_id": "real-voice-xyz"}, client=client
    )
    assert "real-voice-xyz" not in seen["body"]
    assert "real-voice-xyz" not in seen["url"]
    assert "00000000-0000-0000-0000-000000000000" in seen["body"]


@pytest.mark.parametrize(
    ("provider", "host", "voice_field", "voice"),
    [
        ("gemini", "generativelanguage.googleapis.com", None, "Kore"),
        ("xai", "api.x.ai", "voice_id", "ara"),
        ("assemblyai", "tts.us.assemblyai.com", "voice", "aai-audrey"),
    ],
)
async def test_voice_preset_key_check_synthesizes_with_the_workspace_key(
    monkeypatch, provider, host, voice_field, voice
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "gemini_voice_id", "Kore")

    def respond(request):
        assert request.url.host == host
        body = json.loads(request.content)
        if provider == "gemini":
            assert request.headers["x-goog-api-key"] == "workspace-key"
            assert (
                body["generationConfig"]["speechConfig"]["voiceConfig"]["voice"]
                == voice
            )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"inlineData": {"data": "AQA="}}]}}
                    ]
                },
            )
        assert request.headers["authorization"] == "Bearer workspace-key"
        assert body[voice_field] == voice
        return httpx.Response(200, content=b"\x01\x00")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await validate_provider_key(
            "tts", provider, "workspace-key", {}, client
        ) == ("valid", "ok")


def _elevenlabs(status: int, detail: dict | None) -> httpx.AsyncClient:
    body = {"detail": detail} if detail is not None else {}
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body))
    )


async def test_elevenlabs_voice_not_found_proves_the_key() -> None:
    client = _elevenlabs(
        404, {"type": "not_found", "code": "voice_not_found", "message": "x"}
    )
    status, _ = await validate_provider_key("tts", "elevenlabs", "k", {}, client=client)
    assert status == "valid"


async def test_elevenlabs_legacy_status_field_proves_the_key() -> None:
    client = _elevenlabs(404, {"status": "voice_not_found", "message": "x"})
    status, _ = await validate_provider_key("tts", "elevenlabs", "k", {}, client=client)
    assert status == "valid"


@pytest.mark.parametrize(
    ("code", "detail"),
    [
        (400, {"type": "validation_error", "code": "invalid_parameters"}),
        (400, None),
        (404, {"type": "not_found", "code": "model_not_found"}),
        (422, {"type": "validation_error", "code": "invalid_text"}),
    ],
)
async def test_elevenlabs_other_4xx_is_not_proof(code, detail) -> None:
    # A 400 passed this check while the same key failed on every call.
    client = _elevenlabs(code, detail)
    status, message = await validate_provider_key(
        "tts", "elevenlabs", "k", {}, client=client
    )
    assert status == "indeterminate"
    assert "permissions" in message
    assert f"HTTP {code}" in message
    assert "try again" not in message


@pytest.mark.parametrize(
    "error_type", ["authentication_error", "authorization_error", "payment_required"]
)
async def test_key_error_type_is_invalid_whatever_the_status(error_type) -> None:
    client = _elevenlabs(400, {"type": error_type, "code": "some_code"})
    status, message = await validate_provider_key(
        "tts", "elevenlabs", "k", {}, client=client
    )
    assert status == "invalid"
    assert "some_code" in message


async def test_payment_required_is_invalid() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(402, json={}))
    )
    status, _ = await validate_provider_key("stt", "deepgram", "k", {}, client=client)
    assert status == "invalid"


async def test_odd_error_type_never_raises() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(400, json={"detail": {"type": ["x"]}})
        )
    )
    status, _ = await validate_provider_key("tts", "elevenlabs", "k", {}, client=client)
    assert status == "indeterminate"


async def test_rate_limit_says_try_again_not_check_the_account() -> None:
    client = _elevenlabs(429, {"type": "rate_limit_error", "code": "system_busy"})
    status, message = await validate_provider_key(
        "tts", "elevenlabs", "k", {}, client=client
    )
    assert status == "indeterminate"
    assert "try again" in message
    assert "permissions" not in message


async def test_error_pages_never_reach_the_message() -> None:
    page = '<!DOCTYPE html><html><meta http-equiv="Content-Type" content="x">'
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(503, text=page))
    )
    _, message = await validate_provider_key("tts", "cartesia", "k", {}, client=client)
    assert "<" not in message
