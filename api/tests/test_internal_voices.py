import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import FastAPI
from hailhq.api.routes.internal import voices
from hailhq.core.config import settings
from hailhq.core.db import get_session

from .test_internal_dsar import _signed, internal_secret_set  # noqa: F401

pytestmark = pytest.mark.usefixtures("internal_secret_set")


@pytest.fixture
def voice_app(monkeypatch):
    voices._samples.clear()
    monkeypatch.setattr(
        voices,
        "voice_catalogue",
        AsyncMock(
            return_value={
                "voices": [
                    {"id": "known", "provider": "cartesia", "model": "sonic-3.5"}
                ],
                "languages": [
                    {"code": "en", "name": "English"},
                    {"code": "fr", "name": "French"},
                ],
                "default_voice": None,
                "partial": False,
            }
        ),
    )
    app = FastAPI()
    app.include_router(voices.router)
    return app


async def test_catalogue_requires_signature_and_valid_language(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        assert (await client.get("/internal/voices")).status_code == 401
        assert (
            await client.get("/internal/voices?language=invalid", headers=_signed(b""))
        ).status_code == 422
        response = await client.get(
            "/internal/voices?language=fr", headers=_signed(b"")
        )
        assert response.status_code == 200
        voices.voice_catalogue.assert_awaited_once_with(
            "fr", include_direct=False, accent=None
        )
        assert response.json()["languages"][1]["code"] == "fr"


async def test_preview_is_fixed_text_cached_and_rejects_arbitrary_voices(
    voice_app, monkeypatch
):
    import json

    monkeypatch.setattr(settings, "cartesia_api_key", "test-key")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock(assert_all_called=False) as mock:
            synthesis = mock.post("https://api.cartesia.ai/tts/bytes").mock(
                return_value=httpx.Response(200, content=b"RIFF-sample")
            )
            for _ in range(2):
                body = b'{"voice_id":"known","provider":"cartesia","language":"fr"}'
                response = await client.post(
                    "/internal/voices/preview", content=body, headers=_signed(body)
                )
                assert response.status_code == 200
                assert response.content == b"RIFF-sample"
            assert synthesis.call_count == 1
            payload = json.loads(synthesis.calls[0].request.content)
            assert payload["language"] == "fr"
            assert payload["transcript"] == voices._HELLO["fr"]
            body = b'{"voice_id":"arbitrary","provider":"cartesia","language":"fr"}'
            response = await client.post(
                "/internal/voices/preview", content=body, headers=_signed(body)
            )
            assert response.status_code == 422
            assert synthesis.call_count == 1


async def test_preview_uses_xai_for_an_advertised_voice(voice_app, monkeypatch):
    monkeypatch.setattr(settings, "xai_api_key", "house-key")
    voices.voice_catalogue.return_value["voices"] = [
        {"id": "ara", "provider": "xai", "model": "tts"}
    ]
    body = b'{"voice_id":"ara","provider":"xai","language":"en"}'

    with respx.mock as mock:
        synthesis = mock.post("https://api.x.ai/v1/tts").respond(
            200, content=b"\x00\x01"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/internal/voices/preview", content=body, headers=_signed(body)
            )
        assert response.status_code == 200
        assert response.content.startswith(b"RIFF")
        assert synthesis.calls[0].request.headers["authorization"] == "Bearer house-key"
    voices.voice_catalogue.assert_awaited_once_with(
        "en", include_direct=True, accent=None
    )


async def test_line_keeps_the_existing_provider_scope(voice_app):
    body = b'{"voice_id":"ara","provider":"xai","language":"en","text":"Hello."}'
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/internal/voices/line", content=body, headers=_signed(body)
        )
    assert response.status_code == 422
    voices.voice_catalogue.assert_not_awaited()


async def test_preview_provider_failure_returns_retryable_error(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock:
            respx.post("https://api.cartesia.ai/tts/bytes").mock(
                return_value=httpx.Response(503)
            )
            body = b'{"voice_id":"known","provider":"cartesia","language":"en"}'
            response = await client.post(
                "/internal/voices/preview", content=body, headers=_signed(body)
            )
            assert response.status_code == 503


async def test_provider_identity_prevents_cross_provider_preview(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        body = b'{"voice_id":"known","provider":"elevenlabs","language":"en"}'
        response = await client.post(
            "/internal/voices/preview", content=body, headers=_signed(body)
        )
        assert response.status_code == 422


async def test_elevenlabs_preview_uses_verified_model_and_wav_envelope(voice_app):
    import io
    import json
    import wave

    voices.voice_catalogue.return_value["voices"] = [
        {"id": "known", "provider": "elevenlabs", "model": "verified-model"}
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock:
            route = respx.post(
                "https://api.elevenlabs.io/v1/text-to-speech/known"
            ).mock(return_value=httpx.Response(200, content=b"\x01\x00" * 24))
            body = b'{"voice_id":"known","provider":"elevenlabs","language":"en"}'
            response = await client.post(
                "/internal/voices/preview", content=body, headers=_signed(body)
            )
            assert response.status_code == 200
            assert response.headers["content-type"] == "audio/wav"
            with wave.open(io.BytesIO(response.content)) as audio:
                assert audio.getframerate() == 24000
                assert audio.getnframes() == 24
            assert (
                json.loads(route.calls[0].request.content)["model_id"]
                == "verified-model"
            )
            voices.voice_catalogue.return_value["voices"][0]["model"] = "updated-model"
            await client.post(
                "/internal/voices/preview", content=body, headers=_signed(body)
            )
            assert route.call_count == 2


async def test_preview_rejects_path_like_ids(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        body = b'{"voice_id":"../other","provider":"elevenlabs","language":"en"}'
        response = await client.post(
            "/internal/voices/preview", content=body, headers=_signed(body)
        )
        assert response.status_code == 422


async def test_preview_locks_serialize_one_sample_and_never_outlive_requests(
    monkeypatch,
):
    import asyncio

    voices._samples.clear()
    voices._sample_locks.clear()
    body = voices.PreviewIn(language="en", provider="cartesia", voice_id="known")
    release = asyncio.Event()
    running, peak, calls = 0, 0, 0

    async def slow_audio(body, model, text):
        nonlocal running, peak, calls
        calls += 1
        running += 1
        peak = max(peak, running)
        await release.wait()
        running -= 1
        return b"audio"

    monkeypatch.setattr(voices, "_synthesize", slow_audio)
    args = (body, "sonic-3.5", "hello", voices._samples, 10)
    first = asyncio.create_task(voices._audio(*args))
    second = asyncio.create_task(voices._audio(*args))
    await asyncio.sleep(0)
    digest = hashlib.sha256(b"hello").hexdigest()
    key = ("cartesia", "sonic-3.5", "en", "known", digest)
    assert voices._sample_locks[key][1] == 2
    release.set()
    assert await asyncio.gather(first, second) == [b"audio", b"audio"]
    assert peak == 1
    assert calls == 1
    assert voices._sample_locks == {}


async def test_failed_preview_synthesis_drops_its_lock(monkeypatch):
    voices._samples.clear()
    voices._sample_locks.clear()
    body = voices.PreviewIn(language="en", provider="cartesia", voice_id="known")
    monkeypatch.setattr(
        voices, "_synthesize", AsyncMock(side_effect=httpx.ConnectError("down"))
    )
    with pytest.raises(httpx.ConnectError):
        await voices._audio(body, "sonic-3.5", "hello", voices._samples, 10)
    assert voices._sample_locks == {}


def _line(text, voice_id="known", provider="cartesia", language="en"):
    return json.dumps(
        {
            "voice_id": voice_id,
            "provider": provider,
            "language": language,
            "text": text,
        }
    ).encode()


async def test_line_requires_signature(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        response = await client.post("/internal/voices/line", content=_line("Hi"))
        assert response.status_code == 401


async def test_line_speaks_text_and_caches_per_text(voice_app, monkeypatch):
    voices._lines.clear()
    monkeypatch.setattr(settings, "cartesia_api_key", "test-key")
    first_line = "Hi, this is an AI assistant answering on behalf of Acme."
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock:
            synthesis = respx.post("https://api.cartesia.ai/tts/bytes").mock(
                return_value=httpx.Response(200, content=b"RIFF-line")
            )
            for _ in range(2):
                body = _line(f"  {first_line} ")
                response = await client.post(
                    "/internal/voices/line", content=body, headers=_signed(body)
                )
                assert response.status_code == 200
                assert response.headers["content-type"] == "audio/wav"
                assert response.content == b"RIFF-line"
            assert synthesis.call_count == 1
            payload = json.loads(synthesis.calls[0].request.content)
            assert payload["transcript"] == first_line
            assert payload["voice"] == "known"
            body = _line("Hi, this is Acme.")
            response = await client.post(
                "/internal/voices/line", content=body, headers=_signed(body)
            )
            assert response.status_code == 200
            assert synthesis.call_count == 2
            payload = json.loads(synthesis.calls[1].request.content)
            assert payload["transcript"] == "Hi, this is Acme."
    assert len(voices._lines) == 2
    assert voices._samples == {}


async def test_line_cache_stays_bounded(monkeypatch):
    voices._lines.clear()
    voices._sample_locks.clear()
    monkeypatch.setattr(voices, "_synthesize", AsyncMock(return_value=b"audio"))
    body = voices.PreviewIn(language="en", provider="cartesia", voice_id="known")
    for i in range(voices._LINE_CAP + 5):
        await voices._audio(
            body, "sonic-3.5", f"line {i}", voices._lines, voices._LINE_CAP
        )
    assert len(voices._lines) == voices._LINE_CAP


async def test_elevenlabs_line_sends_text(voice_app):
    voices._lines.clear()
    voices.voice_catalogue.return_value["voices"] = [
        {"id": "known", "provider": "elevenlabs", "model": "verified-model"}
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock:
            route = respx.post(
                "https://api.elevenlabs.io/v1/text-to-speech/known"
            ).mock(return_value=httpx.Response(200, content=b"\x01\x00" * 24))
            body = _line("Hi from Acme.", provider="elevenlabs")
            response = await client.post(
                "/internal/voices/line", content=body, headers=_signed(body)
            )
            assert response.status_code == 200
            assert response.content.startswith(b"RIFF")
            payload = json.loads(route.calls[0].request.content)
            assert payload["text"] == "Hi from Acme."
            assert payload["model_id"] == "verified-model"


async def test_line_rejects_non_catalogue_voice(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock:
            synthesis = respx.post("https://api.cartesia.ai/tts/bytes")
            body = _line("Hi", voice_id="arbitrary")
            response = await client.post(
                "/internal/voices/line", content=body, headers=_signed(body)
            )
            assert response.status_code == 422
            assert response.json()["detail"] == "Choose one of the suggested voices."
            assert synthesis.call_count == 0


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("", 422),
        ("   ", 422),
        ("a" * 401, 422),
        ("Hi\nthere", 422),
        ("Hi\x00", 422),
        ("Hi\x1b[31m", 422),
        ("a" * 400, 200),
    ],
)
async def test_line_text_limits(voice_app, monkeypatch, text, status):
    voices._lines.clear()
    monkeypatch.setattr(voices, "_synthesize", AsyncMock(return_value=b"audio"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        body = _line(text)
        response = await client.post(
            "/internal/voices/line", content=body, headers=_signed(body)
        )
        assert response.status_code == status


async def test_line_provider_failure_returns_retryable_error(voice_app):
    voices._lines.clear()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        with respx.mock:
            respx.post("https://api.cartesia.ai/tts/bytes").mock(
                return_value=httpx.Response(503)
            )
            body = _line("Hi from Acme.")
            response = await client.post(
                "/internal/voices/line", content=body, headers=_signed(body)
            )
            assert response.status_code == 503
            assert response.json()["detail"] == "This line could not play. Try again."
    assert voices._lines == {}


def _workspace_app(monkeypatch, row, agent=None):
    """The workspace-line route with a stubbed saved speech row and agent."""
    voices._lines.clear()
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    monkeypatch.setattr(settings, "cartesia_voice_id", "house-default")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "google_cloud_project", "")
    monkeypatch.setattr(settings, "xai_api_key", "")
    monkeypatch.setattr(settings, "assemblyai_api_key", "")
    monkeypatch.setattr(
        voices,
        "load_org_provider_configs",
        AsyncMock(return_value={"tts": row} if row else {}),
    )
    session = AsyncMock()
    session.scalar.return_value = agent
    app = FastAPI()
    app.include_router(voices.router)

    async def stub_db():
        yield session

    app.dependency_overrides[get_session] = stub_db
    return app, session


def _row(provider="cartesia", params=None, key=None, fallback=False):
    return SimpleNamespace(
        provider=provider,
        params=params or {},
        encrypted_api_key=key,
        fallback_enabled=fallback,
    )


def _workspace_line(**extra) -> bytes:
    body = {
        "organization_id": "00000000-0000-4000-8000-000000000001",
        "text": "Hi, this is the front desk.",
        **extra,
    }
    return json.dumps(body).encode()


async def _post(app, body):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            "/internal/voices/workspace-line", content=body, headers=_signed(body)
        )


async def test_workspace_line_plays_the_saved_voice(monkeypatch):
    agent = SimpleNamespace(
        voice_config={"voice_id": "agent-voice", "voice_provider": "cartesia"}
    )
    app, _ = _workspace_app(monkeypatch, _row(params={"voice_id": "row-voice"}), agent)
    with respx.mock:
        synthesis = respx.post("https://api.cartesia.ai/tts/bytes").mock(
            return_value=httpx.Response(200, content=b"RIFF-row")
        )
        response = await _post(app, _workspace_line())
        assert response.status_code == 200
        assert response.content == b"RIFF-row"
        assert json.loads(synthesis.calls[0].request.content)["voice"] == "row-voice"
        # An agent's saved voice wins over the workspace voice.
        agent_id = "00000000-0000-4000-8000-000000000002"
        response = await _post(app, _workspace_line(agent_id=agent_id))
        assert json.loads(synthesis.calls[1].request.content)["voice"] == "agent-voice"


async def test_workspace_line_never_plays_a_voice_the_caller_names(monkeypatch):
    app, _ = _workspace_app(monkeypatch, None)
    response = await _post(
        app, _workspace_line(voice_id="any-voice", voice_provider="cartesia")
    )
    assert response.status_code == 422


async def test_workspace_line_needs_the_organizations_own_agent(monkeypatch):
    app, session = _workspace_app(monkeypatch, None, agent=None)
    agent_id = "00000000-0000-4000-8000-000000000002"
    response = await _post(app, _workspace_line(agent_id=agent_id))
    assert response.status_code == 404
    query = str(session.scalar.await_args.args[0])
    assert "organization_id" in query


async def test_workspace_line_moves_to_the_next_voice_when_one_fails(monkeypatch):
    agent = SimpleNamespace(
        voice_config={"voice_id": "gone-voice", "voice_provider": "cartesia"}
    )
    app, _ = _workspace_app(monkeypatch, None, agent)
    agent_id = "00000000-0000-4000-8000-000000000002"
    with respx.mock:
        synthesis = respx.post("https://api.cartesia.ai/tts/bytes").mock(
            side_effect=[httpx.Response(500), httpx.Response(200, content=b"RIFF-ok")]
        )
        response = await _post(app, _workspace_line(agent_id=agent_id))
    assert response.status_code == 200
    voices_tried = [json.loads(c.request.content)["voice"] for c in synthesis.calls]
    assert voices_tried == ["gone-voice", "house-default"]


async def test_workspace_line_does_not_spend_the_workspaces_own_key(monkeypatch):
    app, _ = _workspace_app(monkeypatch, _row(key=b"stored"))
    response = await _post(app, _workspace_line())
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Playback is not available for a voice on your own provider key."
    )


async def test_workspace_line_with_no_voice_for_the_language(monkeypatch):
    app, _ = _workspace_app(monkeypatch, None)
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    response = await _post(app, _workspace_line())
    assert response.status_code == 409
    assert response.json()["detail"] == "No voice is available for this language."


async def test_workspace_line_plays_hails_voices_when_the_own_key_cannot_speak(
    monkeypatch,
):
    # Own ElevenLabs key, fallback on, a language ElevenLabs does not speak:
    # calls speak Hail's voices, so playback does too.
    row = _row("elevenlabs", {"language": "th"}, key=b"stored", fallback=True)
    app, _ = _workspace_app(monkeypatch, row)
    with respx.mock:
        synthesis = respx.post("https://api.cartesia.ai/tts/bytes").mock(
            return_value=httpx.Response(200, content=b"RIFF-th")
        )
        response = await _post(app, _workspace_line())
    assert response.status_code == 200
    # Hail's Cartesia default speaks, in the row's language.
    played = json.loads(synthesis.calls[0].request.content)
    assert (played["voice"], played["language"]) == ("house-default", "th")


async def test_catalogue_passes_a_known_accent_and_refuses_others(voice_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/internal/voices?language=en&include_direct=true&accent=GB",
            headers=_signed(b""),
        )
        assert response.status_code == 200
        voices.voice_catalogue.assert_awaited_once_with(
            "en", include_direct=True, accent="GB"
        )
        # Not an accent of the language, or not a region code.
        for query in ("language=fr&accent=GB", "language=en&accent=XX", "accent=gb"):
            response = await client.get(
                f"/internal/voices?{query}", headers=_signed(b"")
            )
            assert response.status_code == 422
    voices.voice_catalogue.assert_awaited_once()


async def test_preview_looks_the_voice_up_under_its_accent(voice_app, monkeypatch):
    monkeypatch.setattr(voices, "_synthesize", AsyncMock(return_value=b"\x00\x01"))
    voices.voice_catalogue.return_value["voices"] = [
        {"id": "en-gb-csagent-10", "provider": "gemini", "model": "tts"}
    ]
    body = (
        b'{"voice_id":"en-gb-csagent-10","provider":"gemini",'
        b'"language":"en","accent":"GB"}'
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/internal/voices/preview", content=body, headers=_signed(body)
        )
    assert response.status_code == 200
    voices.voice_catalogue.assert_awaited_once_with(
        "en", include_direct=True, accent="GB"
    )


async def test_preview_with_an_accent_refuses_another_provider(voice_app):
    body = (
        b'{"voice_id":"en-gb-csagent-10","provider":"cartesia",'
        b'"language":"en","accent":"GB"}'
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=voice_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/internal/voices/preview", content=body, headers=_signed(body)
        )
    assert response.status_code == 422
    voices.voice_catalogue.assert_not_awaited()
