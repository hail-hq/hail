import asyncio
import json
import threading
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from hailhq.core import approved_voices, google_cloud, provider_validation
from hailhq.core import voice_catalog as catalog
from hailhq.core.approved_voices import ApprovedVoice
from hailhq.core.config import settings
from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.core.provider_validation import validate_tts_voice_selection
from hailhq.core.schemas import VoiceConfig

# The autouse fixture stubs the list loader; these tests use the real one.
_FETCH_PRESET_VOICES = catalog._fetch_preset_voices


@pytest.mark.parametrize(
    ("location", "host"),
    [
        ("global", "aiplatform.googleapis.com"),
        ("eu", "aiplatform.eu.rep.googleapis.com"),
        ("us", "aiplatform.us.rep.googleapis.com"),
    ],
)
async def test_managed_gemini_preview_uses_the_vertex_location(
    monkeypatch, location, host
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "google_cloud_location", location)
    monkeypatch.setattr(
        google_cloud, "_headers", lambda url: {"Authorization": "Bearer adc-token"}
    )

    def respond(request):
        assert request.url.host == host
        assert f"/projects/hail-speech/locations/{location}/" in request.url.path
        assert request.headers["Authorization"] == "Bearer adc-token"
        assert "x-goog-api-key" not in request.headers
        assert json.loads(request.content)["generationConfig"]["responseFormat"] == [
            {"audio": {"mimeType": "AUDIO_L16"}}
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"inlineData": {"data": "AQA="}}]}}
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await catalog.synthesize_preset(client, "gemini", "Charon", "Hi.")
    assert result == b"\x01\x00"


async def test_unsupported_vertex_location_makes_gemini_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "google_cloud_location", "us-central1")
    assert not await catalog.preset_credentials_available("gemini")


async def test_vertex_credentials_are_looked_up_once(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "google_cloud_location", "global")
    monkeypatch.setattr(
        google_cloud, "_auth", {"credentials": None, "failed_at": None, "slow": False}
    )
    lookups = []

    def missing(**kwargs):
        lookups.append(kwargs)
        raise google_cloud.GoogleAuthError("no credentials")

    monkeypatch.setattr(google_cloud.google.auth, "default", missing)
    assert not await catalog.preset_credentials_available("gemini")
    assert not await catalog.preset_credentials_available("gemini")
    assert len(lookups) == 1

    found = object()
    monkeypatch.setattr(
        google_cloud, "_auth", {"credentials": None, "failed_at": 0, "slow": False}
    )
    monkeypatch.setattr(google_cloud.time, "monotonic", lambda: 1000.0)

    def available(**kwargs):
        lookups.append(kwargs)
        return found, "hail-speech"

    monkeypatch.setattr(google_cloud.google.auth, "default", available)
    assert await catalog.preset_credentials_available("gemini")
    assert await catalog.preset_credentials_available("gemini")
    assert google_cloud._credentials() is found
    assert len(lookups) == 2


async def test_slow_vertex_lookup_is_not_repeated_on_each_load(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "google_cloud_location", "global")
    monkeypatch.setattr(google_cloud, "AUTH_TIMEOUT", 0.05)
    auth = {"credentials": None, "failed_at": None, "slow": False}
    monkeypatch.setattr(google_cloud, "_auth", auth)
    lookups = []
    release = threading.Event()

    def slow(**kwargs):
        lookups.append(kwargs)
        release.wait(5)
        raise google_cloud.GoogleAuthError("no credentials")

    monkeypatch.setattr(google_cloud.google.auth, "default", slow)
    assert not await catalog.preset_credentials_available("gemini")
    assert not await catalog.preset_credentials_available("gemini")

    # Let the lookup thread finish before the patched state is restored.
    timed_out_at = auth["failed_at"]
    assert timed_out_at is not None
    release.set()
    for _ in range(200):
        if auth["failed_at"] != timed_out_at:
            break
        await asyncio.sleep(0.01)
    assert auth["failed_at"] != timed_out_at
    assert len(lookups) == 1


async def test_slow_vertex_lookup_in_a_preview_starts_the_retry_wait(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "google_cloud_location", "global")
    monkeypatch.setattr(google_cloud, "AUTH_TIMEOUT", 0.05)
    auth = {"credentials": None, "failed_at": None, "slow": False}
    monkeypatch.setattr(google_cloud, "_auth", auth)
    lookups = []
    release = threading.Event()

    def slow(**kwargs):
        lookups.append(kwargs)
        release.wait(5)
        raise google_cloud.GoogleAuthError("no credentials")

    monkeypatch.setattr(google_cloud.google.auth, "default", slow)
    async with httpx.AsyncClient() as client:
        for _ in range(2):
            with pytest.raises(ValueError, match="credentials are unavailable"):
                await catalog.synthesize_preset(client, "gemini", "Charon", "Hi.")

    timed_out_at = auth["failed_at"]
    assert timed_out_at is not None
    release.set()
    for _ in range(200):
        if auth["failed_at"] != timed_out_at:
            break
        await asyncio.sleep(0.01)
    assert auth["failed_at"] != timed_out_at
    assert len(lookups) == 1


@pytest.fixture(autouse=True)
def catalogue_settings(monkeypatch):
    catalog._cache.clear()
    monkeypatch.setattr(settings, "cartesia_api_key", "cart-key")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "cartesia_voice_id", "current")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "elevenlabs_model", "test-model")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "")
    monkeypatch.setattr(approved_voices, "APPROVED_VOICES", {})
    monkeypatch.setattr(settings, "cartesia_model_languages", {})


def cart_row(id="current", language="en", **extra):
    return {
        "id": id,
        "name": id.title(),
        "language": language,
        "access": "public",
        "status": "active",
        "gender": "masculine",
        **extra,
    }


def cart_choices(rows, language="en"):
    return catalog.cartesia_choices(rows, language, settings.cartesia_model)


def test_shortlist_preserves_configured_default_and_metadata_variety():
    rows = [
        cart_row(),
        cart_row("woman", gender="feminine"),
        cart_row("other"),
        cart_row("french", "fr"),
        cart_row("private", is_owner=True),
    ]
    voices = catalog.shortlist(cart_choices(rows), "en")
    assert [v["id"] for v in voices] == ["current", "woman", "other"]
    assert [v["id"] for v in catalog.shortlist(cart_choices(rows, "fr"), "fr")] == [
        "french"
    ]


def test_preferences_cannot_bypass_language_eligibility(monkeypatch):
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "fr": (
                ApprovedVoice(
                    provider="cartesia",
                    voice_id="current",
                    gender="female",
                    reason="British default",
                ),
                ApprovedVoice(
                    provider="cartesia",
                    voice_id="french",
                    gender="female",
                    reason="French listening review",
                ),
            )
        },
    )
    voices = catalog.shortlist(
        cart_choices([cart_row(), cart_row("french", "fr")], "fr"), "fr"
    )
    assert [v["id"] for v in voices] == ["french"]


def test_description_keywords_do_not_determine_selection():
    rows = [
        cart_row("a"),
        cart_row("b"),
        cart_row("c"),
        cart_row("z", description="deep calm conversational warm narrator"),
    ]
    assert [v["id"] for v in catalog.shortlist(cart_choices(rows), "en")] == [
        "a",
        "b",
        "c",
    ]


def test_multilingual_accents_confirm_support_without_claiming_native_origin():
    row = cart_row(
        accents=[
            {"accent": "british", "locale": "en-GB", "is_native": True},
            {"accent": "parisian", "locale": "fr_FR", "is_native": False},
        ]
    )
    assert cart_choices([row], "fr")[0]["accent"] == {
        "label": "Parisian",
        "country_code": "FR",
    }
    assert cart_choices([row], "de") == []
    assert catalog.voice_accent(row, "en") == {"label": "British", "country_code": "GB"}


def test_accent_does_not_guess_from_origin_language_or_ambiguous_locales():
    assert catalog.voice_accent({"country": "GB", "language": "en"}, "en") is None
    row = {"accents": [{"accent": "english", "locale": "en", "is_native": True}]}
    assert catalog.voice_accent(row, "en") == {"label": "English", "country_code": None}
    row["accents"].append({"accent": "british", "locale": "en-GB", "is_native": False})
    assert catalog.voice_accent(row, "en") is None


def test_unknown_model_requires_explicit_capability_configuration(monkeypatch):
    assert catalog.cartesia_choices([cart_row()], "en", "custom-model") == []
    monkeypatch.setattr(settings, "cartesia_model_languages", {"custom-model": ["en"]})
    assert len(catalog.cartesia_choices([cart_row()], "en", "custom-model")) == 1
    assert (
        catalog.cartesia_choices([cart_row("french", "fr")], "fr", "custom-model") == []
    )


def _approve(monkeypatch, voice_id):
    """Approve one ElevenLabs voice: the picker offers no other."""
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "fr": (
                ApprovedVoice(
                    provider="elevenlabs",
                    voice_id=voice_id,
                    gender="female",
                    reason="r",
                ),
            )
        },
    )


def test_elevenlabs_requires_both_model_and_voice_language_evidence(monkeypatch):
    _approve(monkeypatch, "one")
    models = [
        {
            "model_id": "model-a",
            "can_do_text_to_speech": True,
            "languages": [{"language_id": "fr"}],
        }
    ]
    rows = [
        {
            "voice_id": "one",
            "name": "One",
            "category": "premade",
            "labels": {"language": "en"},
            "verified_languages": [
                {
                    "language": "fr",
                    "model_id": "model-a",
                    "accent": "standard",
                    "locale": "fr-FR",
                }
            ],
        }
    ]
    assert len(catalog.elevenlabs_choices(rows, models, "fr", "model-a")) == 1
    assert catalog.elevenlabs_choices(rows, models, "en", "model-a") == []
    assert catalog.elevenlabs_choices(rows, models, "fr", "model-b") == []
    rows[0]["verified_languages"][0]["model_id"] = "different"
    assert catalog.elevenlabs_choices(rows, models, "fr", "model-a") == []


def test_identity_includes_provider_and_private_clones_are_not_recommended():
    choices = cart_choices([cart_row("same")])
    choices.append({**choices[0], "provider": "elevenlabs"})
    assert len(catalog.shortlist(choices, "en")) == 2
    assert (
        catalog.cartesia_choices([cart_row(access="private")], "en", "sonic-3.5") == []
    )
    assert (
        catalog.elevenlabs_choices([{"category": "cloned"}], [], "en", "test-model")
        == []
    )


@pytest.mark.parametrize(
    "provider,items,cursor,next_field",
    [
        ("cartesia", "data", "starting_after", "next_page"),
        ("elevenlabs", "voices", "next_page_token", "next_page_token"),
    ],
)
async def test_catalogue_reads_later_pages_and_rejects_a_looping_cursor(
    provider, items, cursor, next_field
):
    url = (
        "https://api.cartesia.ai/voices"
        if provider == "cartesia"
        else "https://api.elevenlabs.io/v2/voices"
    )
    with respx.mock as mock:
        route = mock.get(url).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        items: [{"id": "page-one"}],
                        "has_more": True,
                        next_field: "next",
                    },
                ),
                httpx.Response(
                    200, json={items: [{"id": "page-two"}], "has_more": False}
                ),
            ]
        )
        async with httpx.AsyncClient() as client:
            assert [v["id"] for v in await catalog._pages(client, provider)] == [
                "page-one",
                "page-two",
            ]
            assert route.calls[1].request.url.params[cursor] == "next"
        route.mock(
            return_value=httpx.Response(
                200, json={items: [], "has_more": True, next_field: "loop"}
            )
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ValueError, match="did not advance"):
                await catalog._pages(client, provider)


async def test_missing_cursor_never_silently_returns_page_one():
    with respx.mock:
        respx.get("https://api.cartesia.ai/voices").mock(
            return_value=httpx.Response(200, json={"data": [], "has_more": True})
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ValueError, match="did not advance"):
                await catalog._pages(client, "cartesia")


async def test_failed_provider_keeps_other_choices_and_pipeline_languages(monkeypatch):
    monkeypatch.setattr(settings, "eleven_api_key", "eleven-key")
    monkeypatch.setattr(
        catalog,
        "_provider_catalogue",
        AsyncMock(
            side_effect=[
                {"rows": [cart_row()], "models": []},
                httpx.ConnectError("offline"),
            ]
        ),
    )
    result = await catalog.voice_catalogue("en")
    assert [v["id"] for v in result["voices"]] == ["current"]
    assert result["partial"] is True
    assert {v["code"] for v in result["languages"]} == set(catalog.SUPPORTED_LANGUAGES)


async def test_catalogue_cache_is_reused_and_invalidated_by_model(monkeypatch):
    with respx.mock as mock:
        route = mock.get("https://api.cartesia.ai/voices").mock(
            return_value=httpx.Response(
                200, json={"data": [cart_row()], "has_more": False}
            )
        )
        await catalog.voice_catalogue("en")
        await catalog.voice_catalogue("fr")
        assert route.call_count == 1
        monkeypatch.setattr(settings, "cartesia_model", "sonic-3.6")
        await catalog.voice_catalogue("en")
        assert route.call_count == 2
        assert all(call.request.method == "GET" for call in mock.calls)


async def test_retained_voice_validation_checks_supported_language_without_synthesis():
    with respx.mock as mock:
        mock.get("https://api.cartesia.ai/voices/custom").mock(
            return_value=httpx.Response(200, json=cart_row("custom", access="private"))
        )
        await catalog.validate_voice_language(
            "cartesia", "custom", "sonic-3.5", "customer-key", "en"
        )
        with pytest.raises(ValueError, match="could not be verified"):
            await catalog.validate_voice_language(
                "cartesia", "custom", "sonic-3.5", "customer-key", "fr"
            )
        assert all(call.request.method == "GET" for call in mock.calls)


def test_elevenlabs_tagalog_uses_the_filipino_provider_code(monkeypatch):
    _approve(monkeypatch, "one")
    models = [
        {
            "model_id": "model-a",
            "can_do_text_to_speech": True,
            "languages": [{"language_id": "fil"}],
        }
    ]
    rows = [
        {
            "voice_id": "one",
            "name": "One",
            "category": "premade",
            "verified_languages": [
                {"language": "fil", "model_id": "model-a", "locale": "fil-PH"}
            ],
        }
    ]
    choices = catalog.elevenlabs_choices(rows, models, "tl", "model-a")
    assert [c["language"] for c in choices] == ["tl"]


@pytest.mark.parametrize("gemini_voice", ["Charon", "Kore"])
async def test_catalogue_marks_gemini_as_default_in_every_language_it_speaks(
    monkeypatch, gemini_voice
):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "gemini_voice_id", gemini_voice)
    monkeypatch.setattr(
        catalog,
        "preset_credentials_available",
        AsyncMock(
            side_effect=lambda provider: provider != "assemblyai"
            or bool(settings.assemblyai_api_key)
        ),
    )
    monkeypatch.setattr(settings, "xai_api_key", "xai-key")
    monkeypatch.setattr(settings, "assemblyai_api_key", "assembly-key")
    legacy = await catalog.voice_catalogue("en")
    assert legacy["voices"] == []
    assert legacy["default_voice"] is None
    english = await catalog.voice_catalogue("en", include_direct=True)
    assert english["default_voice"] == {"provider": "gemini", "id": gemini_voice}
    assert english["voices"][0]["name"] == gemini_voice
    assert [voice["id"] for voice in english["voices"]] == [
        gemini_voice,
        "ara",
        "aai-audrey",
    ]
    assert [voice["name"] for voice in english["voices"][1:]] == ["Ara", "Audrey"]
    french = await catalog.voice_catalogue("fr", include_direct=True)
    assert [voice["id"] for voice in french["voices"]] == [
        gemini_voice,
        "ara",
        "aai-audrey",
    ]
    assert {voice["language"] for voice in french["voices"]} == {"fr"}
    # Each preset voice speaks every language: the console marks it so.
    assert all(voice["multilingual"] is True for voice in french["voices"])
    # Calls with no voice inherit Gemini in every language it speaks.
    assert french["default_voice"] == {"provider": "gemini", "id": gemini_voice}
    ukrainian = await catalog.voice_catalogue("uk", include_direct=True)
    assert "gemini" not in {voice["provider"] for voice in ukrainian["voices"]}
    assert ukrainian["default_voice"] is None


async def test_english_audition_keeps_regular_voices_available_for_preview(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(
        catalog,
        "preset_credentials_available",
        AsyncMock(
            side_effect=lambda provider: provider != "assemblyai"
            or bool(settings.assemblyai_api_key)
        ),
    )
    monkeypatch.setattr(settings, "xai_api_key", "xai-key")
    monkeypatch.setattr(settings, "assemblyai_api_key", "")
    monkeypatch.setattr(
        catalog,
        "_provider_catalogue",
        AsyncMock(
            return_value={
                "rows": [
                    cart_row(),
                    cart_row("a-man"),
                    cart_row("b-man"),
                    cart_row("woman", gender="feminine"),
                ],
                "models": [],
            }
        ),
    )

    legacy = await catalog.voice_catalogue("en")
    audition = await catalog.voice_catalogue("en", include_direct=True)
    assert [voice["id"] for voice in legacy["voices"]] == ["current", "woman", "a-man"]
    # Gemini first, then the regular voices, then the other preset voices.
    assert audition["voices"][0]["provider"] == "gemini"
    assert audition["voices"][1:-1] == legacy["voices"]
    assert audition["voices"][-1]["provider"] == "xai"


@pytest.fixture()
def live_lists(monkeypatch):
    monkeypatch.setattr(catalog, "_fetch_preset_voices", _FETCH_PRESET_VOICES)
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(
        google_cloud, "_headers", lambda url: {"Authorization": "Bearer adc-token"}
    )
    # No Google sign-in on the machine is read: the credentials load.
    monkeypatch.setattr(google_cloud, "_credentials", object)
    monkeypatch.setattr(settings, "xai_api_key", "xai-key")
    monkeypatch.setattr(settings, "gemini_voice_id", "Charon")


def _gemini_voice(voice_id, locale, name=None, gender="female"):
    return {
        "id": voice_id,
        "display_name": name or voice_id,
        "language_code": locale,
        "gender": gender,
        "type": "prebuilt",
    }


@respx.mock
async def test_voice_lists_load_every_page_from_each_provider(live_lists):
    gemini = respx.get("https://generativelanguage.googleapis.com/v1beta/voices")
    gemini.side_effect = [
        httpx.Response(
            200,
            json={
                "voices": [_gemini_voice("charon", "en-US", "Charon", "male")],
                "next_page_token": "page-2",
            },
        ),
        httpx.Response(200, json={"voices": [_gemini_voice("fr-ca-1", "fr-CA")]}),
    ]
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "eve", "name": "Eve", "language": "en"}]}
    )

    rows = await catalog.preset_voices("gemini")
    assert [row["id"] for row in rows] == ["charon", "fr-ca-1"]
    assert gemini.calls[0].request.headers["Authorization"] == "Bearer adc-token"
    assert gemini.calls[1].request.url.params["page_token"] == "page-2"
    assert await catalog.preset_voices("xai") == [
        {"id": "eve", "name": "Eve", "gender": "", "locale": None, "accent": ""}
    ]
    # Cached: no second request.
    await catalog.preset_voices("gemini")
    assert gemini.call_count == 2


@respx.mock
async def test_a_call_finds_the_provider_of_a_listed_voice(live_lists):
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200, json={"voices": [_gemini_voice("fr-fr-advisor-1", "fr-FR")]}
    )
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "rex", "name": "Rex"}]}
    )

    assert await catalog.preset_voice_owner("fr-fr-advisor-1") == "gemini"
    assert await catalog.preset_voice_owner("rex") == "xai"
    assert await catalog.preset_voice_owner("charon") == "gemini"
    assert await catalog.preset_voice_owner("aai-audrey") == "assemblyai"
    assert await catalog.preset_voice_owner("a-cartesia-voice") is None
    assert await catalog.preset_voice_owner(None) is None


async def test_a_slow_voice_list_keeps_loading_for_the_next_lookup(
    live_lists, monkeypatch
):
    release = asyncio.Event()

    async def slow(provider, key):
        await release.wait()
        if provider != "xai":
            return []
        return [{"id": "rex", "name": "Rex", "gender": "", "locale": None}]

    monkeypatch.setattr(catalog, "_fetch_preset_voices", slow)
    assert await catalog.preset_voice_owner("rex", timeout=0.01) is None
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # The load kept running, so the next call finds the voice.
    assert await catalog.preset_voice_owner("rex", timeout=0.01) == "xai"


@respx.mock
async def test_a_failed_voice_list_waits_before_it_loads_again(live_lists):
    route = respx.get("https://api.x.ai/v1/tts/voices").respond(500)

    assert await catalog.preset_voices("xai") == []
    assert await catalog.preset_voices("xai") == []
    assert route.call_count == 1


async def test_no_cloud_project_lists_no_gemini_voice(live_lists, monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "")
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(catalog, "_fetch_preset_voices", fetch)

    assert await catalog.preset_voices("gemini") == []
    fetch.assert_not_called()


@respx.mock
async def test_picker_offers_charon_in_every_language(live_lists, monkeypatch):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "assemblyai_api_key", "")
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200,
        json={
            "voices": [
                _gemini_voice("charon", "en-US", "Charon", "male"),
                _gemini_voice("fr-ca-advisor-1", "fr-CA", "Advisor"),
                _gemini_voice("fr-fr-advisor-2", "fr-FR", "Conseiller", "male"),
            ]
        },
    )
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "ara", "name": "Ara"}]}
    )

    english = await catalog.voice_catalogue("en", include_direct=True)
    assert english["voices"][0] | {"model": None} == {
        "provider": "gemini",
        "model": None,
        "id": "Charon",
        "name": "Charon",
        "gender": "male",
        "language": "en",
        "description": "",
        "accent": None,
        "multilingual": True,
    }
    french = await catalog.voice_catalogue("fr", include_direct=True)
    gemini, xai = french["voices"]
    assert (gemini["id"], gemini["name"], gemini["language"]) == (
        "Charon",
        "Charon",
        "fr",
    )
    assert (xai["id"], xai["name"]) == ("ara", "Ara")


@respx.mock
async def test_saving_accepts_any_listed_voice_of_the_provider(live_lists):
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "rex", "name": "Rex"}]}
    )

    await validate_tts_voice_selection(
        "xai", {"voice_id": "rex"}, None, None, saved_voice_id=None
    )
    with pytest.raises(ValueError, match="suggested voice"):
        await validate_tts_voice_selection(
            "xai", {"voice_id": "not-listed"}, None, None, saved_voice_id=None
        )


async def test_gemini_leads_the_non_english_picker(monkeypatch):
    monkeypatch.setattr(settings, "xai_api_key", "xai-key")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(
        catalog, "preset_credentials_available", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        catalog,
        "_provider_catalogue",
        AsyncMock(return_value={"rows": [], "models": []}),
    )
    monkeypatch.setattr(
        catalog,
        "cartesia_choices",
        lambda rows, language, model: [
            {
                "provider": "cartesia",
                "model": model,
                "id": "cartesia-fr",
                "name": "Claire",
                "gender": "female",
                "language": language,
                "description": "",
                "accent": None,
            }
        ],
    )

    french = await catalog.voice_catalogue("fr", include_direct=True)

    assert french["voices"][0]["provider"] == "gemini"
    assert french["voices"][1]["id"] == "cartesia-fr"
    assert {v["provider"] for v in french["voices"][2:]} <= {"xai", "assemblyai"}


@respx.mock
async def test_a_failed_reload_keeps_the_last_good_voice_list(live_lists, monkeypatch):
    route = respx.get("https://api.x.ai/v1/tts/voices")
    route.side_effect = [
        httpx.Response(200, json={"voices": [{"voice_id": "rex", "name": "Rex"}]}),
        httpx.Response(500),
    ]
    assert await catalog.is_preset_voice("xai", "rex")
    loaded_at, rows = catalog._preset_lists["xai"]
    catalog._preset_lists["xai"] = (loaded_at - catalog._PRESET_LIST_TTL - 1, rows)

    # An old list answers at once while a new one loads in the background.
    assert await catalog.is_preset_voice("xai", "rex")
    await catalog._preset_tasks["xai"]
    assert route.call_count == 2
    assert await catalog.is_preset_voice("xai", "rex")
    assert await catalog.preset_voice_owner("rex") == "xai"


@respx.mock
async def test_a_voice_list_that_is_not_an_object_counts_as_failed(live_lists):
    route = respx.get("https://api.x.ai/v1/tts/voices").respond(200, json=[])

    assert await catalog.preset_voices("xai") == []
    assert await catalog.preset_voices("xai") == []
    assert route.call_count == 1


@respx.mock
async def test_saving_a_voice_saves_its_provider(live_lists, monkeypatch):
    monkeypatch.setattr(settings, "cartesia_voice_id", "house-cartesia")
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "rex", "name": "Rex"}]}
    )
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200, json={"voices": []}
    )

    async def provider(voice_id, **extra):
        config = VoiceConfig(voice_id=voice_id, **extra)
        return (await catalog.with_voice_provider(config)).voice_provider

    assert await provider("rex") == "xai"
    assert await provider("Charon") == "gemini"
    assert await provider("house-cartesia") == "cartesia"
    assert await provider("unknown-voice") is None
    assert await provider("rex", voice_provider="elevenlabs") == "elevenlabs"
    assert (await catalog.with_voice_provider(VoiceConfig())).voice_provider is None


@respx.mock
async def test_a_changed_voice_does_not_keep_the_old_provider(live_lists, monkeypatch):
    monkeypatch.setattr(settings, "cartesia_voice_id", "house-cartesia")
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "rex", "name": "Rex"}]}
    )
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200, json={"voices": []}
    )
    saved = {"voice_id": "rex", "voice_provider": "xai"}

    async def provider(voice_id, voice_provider):
        config = VoiceConfig(voice_id=voice_id, voice_provider=voice_provider)
        return (await catalog.with_voice_provider(config, saved)).voice_provider

    # A client edits the saved config and sends the old provider back.
    assert await provider("house-cartesia", "xai") == "cartesia"
    assert await provider("unknown-voice", "xai") is None
    assert await provider("Charon", "xai") == "gemini"
    # The same voice keeps it; a provider the client chose is kept.
    assert await provider("rex", "xai") == "xai"
    assert await provider("unknown-voice", "elevenlabs") == "elevenlabs"
    # A provider no list knows keeps a new voice of its own.
    saved = {"voice_id": "account-voice-a", "voice_provider": "elevenlabs"}
    assert await provider("account-voice-b", "elevenlabs") == "elevenlabs"
    assert await provider("rex", "elevenlabs") == "xai"


def test_clearing_the_voice_clears_its_provider():
    assert VoiceConfig(voice_provider="xai").voice_provider is None
    assert VoiceConfig(voice_id="", voice_provider="xai").voice_provider is None


@respx.mock
async def test_a_voice_is_saved_while_a_list_has_never_loaded(live_lists):
    respx.get("https://api.x.ai/v1/tts/voices").respond(500)
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200, json={"voices": []}
    )

    # A list that cannot load never blocks a save; the call's voices switch.
    saved = await catalog.with_voice_provider(VoiceConfig(voice_id="rex"))
    assert saved.voice_id == "rex" and saved.voice_provider is None
    # A saved default needs no list.
    saved = await catalog.with_voice_provider(VoiceConfig(voice_id="ara"))
    assert saved.voice_provider == "xai"


@pytest.fixture()
def hail_picker(live_lists, monkeypatch):
    """Hail's picker offers one Cartesia voice; every list loads."""
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia-key")
    monkeypatch.setattr(settings, "cartesia_voice_id", "house-default")
    picker = {"voices": [{"provider": "cartesia", "id": "picked"}], "partial": False}

    async def catalogue(language, **_):
        return picker

    monkeypatch.setattr(catalog, "voice_catalogue", catalogue)
    respx.get("https://api.x.ai/v1/tts/voices").respond(
        200, json={"voices": [{"voice_id": "rex", "name": "Rex"}]}
    )
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200, json={"voices": []}
    )
    return picker


@respx.mock
async def test_a_voice_outside_hails_voices_needs_the_workspaces_own_key(
    hail_picker,
):
    save = catalog.with_voice_provider

    # Hail's voices need no key of the workspace's own.
    for voice in ("picked", "house-default", "rex", "Charon"):
        assert (await save(VoiceConfig(voice_id=voice))).voice_id == voice
    with pytest.raises(catalog.VoiceNeedsOwnKey, match="own key"):
        await save(VoiceConfig(voice_id="cloned-voice"))
    with pytest.raises(catalog.VoiceNeedsOwnKey):
        await save(VoiceConfig(voice_id="cloned-voice", voice_provider="cartesia"))
    with pytest.raises(catalog.VoiceNeedsOwnKey):
        await save(VoiceConfig(voice_id="not-listed", voice_provider="xai"))

    # The workspace's own key for the voice's provider allows any of its voices.
    own = await save(VoiceConfig(voice_id="cloned-voice"), own_key_provider="cartesia")
    assert own.voice_id == "cloned-voice"
    with pytest.raises(catalog.VoiceNeedsOwnKey):
        await save(
            VoiceConfig(voice_id="cloned-voice", voice_provider="elevenlabs"),
            own_key_provider="cartesia",
        )
    # A voice already saved is not new.
    kept = await save(
        VoiceConfig(voice_id="cloned-voice"),
        {"voice_id": "cloned-voice", "voice_provider": "cartesia"},
    )
    assert kept.voice_provider == "cartesia"


@respx.mock
async def test_a_voice_that_cannot_be_checked_is_saved(hail_picker):
    hail_picker["partial"] = True

    saved = await catalog.with_voice_provider(VoiceConfig(voice_id="cloned-voice"))

    assert saved.voice_id == "cloned-voice" and saved.voice_provider is None


def test_an_empty_voice_provider_is_not_sent():
    assert VoiceConfig(language="fr").model_dump(exclude_unset=True) == {
        "language": "fr"
    }
    cleared = VoiceConfig(voice_provider="xai")
    assert cleared.voice_provider is None


@respx.mock
async def test_a_workspace_voice_on_hails_key_must_be_one_of_hails(
    hail_picker, monkeypatch
):
    checked = []

    async def language_check(*args):
        checked.append(args[1])

    monkeypatch.setattr(provider_validation, "validate_voice_language", language_check)

    async def select(voice, api_key=None, stored=None, saved=None):
        params = {"voice_id": voice, "language": "en"}
        await validate_tts_voice_selection(
            "cartesia", params, api_key, stored, saved_voice_id=saved
        )

    await select("picked")
    with pytest.raises(ValueError, match="Hail's voices"):
        await select("cloned-voice")
    # The workspace's own key, or the voice it already saved, is allowed.
    await select("cloned-voice", api_key="workspace-key")
    await select("cloned-voice", saved="cloned-voice")
    assert checked == ["picked", "cloned-voice", "cloned-voice"]


@respx.mock
async def test_a_row_on_hails_key_checks_the_voice_with_hails_model(
    hail_picker, monkeypatch
):
    models = []

    async def language_check(*args):
        models.append(args[2])

    monkeypatch.setattr(provider_validation, "validate_voice_language", language_check)
    monkeypatch.setattr(settings, "cartesia_model", "house-model")
    params = {"voice_id": "picked", "language": "en", "model": "older-model"}

    # Calls on Hail's key ignore the row's saved model.
    await validate_tts_voice_selection(
        "cartesia", params, None, None, saved_voice_id=None
    )
    # The workspace's own key speaks the row's model.
    await validate_tts_voice_selection(
        "cartesia", params, "workspace-key", None, saved_voice_id=None
    )
    assert models == ["house-model", "older-model"]


@respx.mock
async def test_a_carried_provider_gives_way_to_hails_picker(hail_picker):
    # MCP and the CLI send the old provider with a new voice.
    saved = {"voice_id": "account-voice", "voice_provider": "elevenlabs"}
    new = VoiceConfig(voice_id="picked", voice_provider="elevenlabs")

    out = await catalog.with_voice_provider(new, saved)

    assert out.voice_provider == "cartesia"


@respx.mock
async def test_a_saved_voice_resent_with_another_provider_is_checked(hail_picker):
    # An older save has no provider: a provider named now is not trusted.
    old = {"voice_id": "cloned-voice", "voice_provider": None}
    out = await catalog.with_voice_provider(
        VoiceConfig(voice_id="cloned-voice", voice_provider="cartesia"), old
    )
    assert out.voice_provider is None
    # A saved provider is kept; naming another one is a new choice.
    saved = {"voice_id": "cloned-voice", "voice_provider": "elevenlabs"}
    out = await catalog.with_voice_provider(
        VoiceConfig(voice_id="cloned-voice", voice_provider="elevenlabs"), saved
    )
    assert out.voice_provider == "elevenlabs"
    with pytest.raises(catalog.VoiceNeedsOwnKey):
        await catalog.with_voice_provider(
            VoiceConfig(voice_id="cloned-voice", voice_provider="cartesia"), saved
        )


@respx.mock
async def test_a_listed_provider_is_kept_while_its_list_cannot_load(live_lists):
    respx.get("https://api.x.ai/v1/tts/voices").respond(500)
    respx.get("https://generativelanguage.googleapis.com/v1beta/voices").respond(
        200, json={"voices": []}
    )
    saved = {"voice_id": "ara", "voice_provider": "xai"}

    out = await catalog.with_voice_provider(
        VoiceConfig(voice_id="eve", voice_provider="xai"), saved
    )

    assert out.voice_provider == "xai"


@respx.mock
async def test_a_gemini_voice_gemini_does_not_list_is_not_kept(hail_picker):
    # Gemini's list does not name the voice: the old provider is dropped, so
    # Hail's picker voice is saved.
    saved = {"voice_id": "Charon", "voice_provider": "gemini"}

    out = await catalog.with_voice_provider(
        VoiceConfig(voice_id="picked", voice_provider="gemini"), saved
    )

    assert out.voice_id == "picked" and out.voice_provider is None


@respx.mock
async def test_a_row_without_a_language_is_checked_in_every_language(hail_picker):
    params = {"voice_id": "picked"}
    await provider_validation.require_hail_voice(
        "cartesia", params, None, None, saved_voice_id=None
    )
    with pytest.raises(ValueError, match="Hail's voices"):
        await provider_validation.require_hail_voice(
            "cartesia", {"voice_id": "cloned-voice"}, None, None, saved_voice_id=None
        )


@respx.mock
async def test_a_row_language_the_provider_cannot_speak_is_still_checked(
    hail_picker,
):
    # Saved now and moved to a language the provider speaks later, the voice
    # would skip the check as already saved: so it is checked now.
    with pytest.raises(ValueError, match="Hail's voices"):
        await provider_validation.require_hail_voice(
            "elevenlabs",
            {"voice_id": "cloned-voice", "language": "th"},
            None,
            None,
            saved_voice_id=None,
        )


def test_approved_voices_are_one_to_three_per_supported_language():
    ids = [v.voice_id for vs in approved_voices.APPROVED_VOICES.values() for v in vs]
    assert len(ids) == len(set(ids))
    for language, voices in approved_voices.APPROVED_VOICES.items():
        assert language in SUPPORTED_LANGUAGES
        assert 1 <= len(voices) <= 3
        assert all(v.provider in SUPPORTED_LANGUAGES[language].tts for v in voices)


def test_a_language_with_approved_voices_offers_only_those(monkeypatch):
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "en": (
                ApprovedVoice(
                    provider="cartesia", voice_id="woman", gender="female", reason="r"
                ),
            )
        },
    )
    rows = [cart_row(), cart_row("woman", gender="feminine"), cart_row("other")]

    assert [v["id"] for v in catalog.shortlist(cart_choices(rows), "en")] == ["woman"]


def test_elevenlabs_offers_approved_library_voices_but_no_other_saved_voice(
    monkeypatch,
):
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "fr": (
                ApprovedVoice(
                    provider="elevenlabs", voice_id="kept", gender="female", reason="r"
                ),
            )
        },
    )
    models = [
        {
            "model_id": "model-a",
            "can_do_text_to_speech": True,
            "languages": [{"language_id": "fr"}],
        }
    ]
    verified = [{"language": "fr", "model_id": "model-a", "locale": "fr-FR"}]
    rows = [
        {
            "voice_id": v,
            "name": v,
            "category": "professional",
            "verified_languages": verified,
        }
        for v in ("kept", "clone")
    ]

    choices = catalog.elevenlabs_choices(rows, models, "fr", "model-a")

    assert [c["id"] for c in choices] == ["kept"]


@respx.mock
async def test_an_approved_voice_keeps_its_provider_in_any_language(
    hail_picker, monkeypatch
):
    # An agent with no language of its own, moving off a Cartesia voice.
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "es": (
                ApprovedVoice(
                    provider="elevenlabs",
                    voice_id="regina",
                    gender="female",
                    reason="r",
                ),
            )
        },
    )
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    saved = {"voice_id": "picked", "voice_provider": "cartesia"}

    out = await catalog.with_voice_provider(
        VoiceConfig(voice_id="regina", voice_provider="cartesia"), saved
    )

    assert out.voice_provider == "elevenlabs"


def test_a_row_on_hails_key_must_use_hails_model(monkeypatch):
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.6")
    check = provider_validation.require_hail_model

    check("cartesia", {"model": "sonic-3.6"}, None, None)
    check("cartesia", {}, None, None)
    with pytest.raises(ValueError, match="Hail's model"):
        check("cartesia", {"model": "sonic-2"}, None, None)
    # The workspace's own key may choose any model.
    check("cartesia", {"model": "sonic-2"}, "workspace-key", None)
    check("cartesia", {"model": "sonic-2"}, None, b"stored")
    # A row resent with its saved model still saves a new voice or language.
    check("cartesia", {"model": "sonic-2"}, None, None, saved_model="sonic-2")
    with pytest.raises(ValueError, match="Hail's model"):
        check("cartesia", {"model": "sonic-3"}, None, None, saved_model="sonic-2")


async def test_an_approved_voice_is_hails_only_for_its_provider_with_hails_key(
    monkeypatch,
):
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "es": (
                ApprovedVoice(
                    provider="elevenlabs",
                    voice_id="regina",
                    gender="female",
                    reason="r",
                ),
            )
        },
    )
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "cartesia_voice_id", "")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "")

    async def catalogue(language, **_):
        return {"voices": [], "partial": False}

    monkeypatch.setattr(catalog, "voice_catalogue", catalogue)

    assert await catalog.is_hail_voice("elevenlabs", "regina", "en") is True
    # The voice is not Cartesia's.
    assert await catalog.is_hail_voice("cartesia", "regina", "en") is False
    # A default voice is Hail's only for its own provider.
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "eleven-default")
    assert await catalog.is_hail_voice("elevenlabs", "eleven-default", "en") is True
    assert await catalog.is_hail_voice(None, "eleven-default", "en") is True
    assert await catalog.is_hail_voice("cartesia", "eleven-default", "en") is False
    # Without Hail's ElevenLabs key, Hail does not offer it.
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    assert await catalog.is_hail_voice("elevenlabs", "regina", "en") is False


def test_elevenlabs_offers_no_default_voice_it_retires():
    models = [
        {
            "model_id": "model-a",
            "can_do_text_to_speech": True,
            "languages": [{"language_id": "fr"}],
        }
    ]
    verified = [{"language": "fr", "model_id": "model-a", "locale": "fr-FR"}]
    rows = [
        {
            "voice_id": "old",
            "name": "Old",
            "category": "premade",
            "verified_languages": verified,
        }
    ]

    assert catalog.elevenlabs_choices(rows, models, "fr", "model-a") == []


UNSAFE_VOICE_IDS = ["../voices", "a/b", "x?y=1", "%2e%2e", "", "a" * 129]


@pytest.fixture
def requests_sent(monkeypatch):
    """Every HTTP request an httpx client tries to send."""
    sent = []

    async def record(self, request, **kwargs):
        sent.append(str(request.url))
        raise httpx.ConnectError("blocked in test", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    return sent


@pytest.mark.parametrize("provider", ["cartesia", "elevenlabs"])
@pytest.mark.parametrize("voice_id", UNSAFE_VOICE_IDS)
async def test_validate_voice_language_sends_no_request_for_a_non_plain_id(
    provider, voice_id, requests_sent
):
    with pytest.raises(ValueError):
        await catalog.validate_voice_language(provider, voice_id, "model-a", "k", "de")
    assert requests_sent == []


async def test_validate_voice_language_asks_for_a_plain_id(requests_sent):
    """Guards the guard: a plain id reaches the provider, URL-encoded."""
    with pytest.raises(httpx.ConnectError):
        await catalog.validate_voice_language(
            "cartesia", "plain-id_1", "model-a", "k", "de"
        )
    assert requests_sent == ["https://api.cartesia.ai/voices/plain-id_1"]


@pytest.mark.parametrize("voice_id", [*UNSAFE_VOICE_IDS, None, 7])
def test_voice_url_segment_rejects_anything_but_a_plain_id(voice_id):
    assert catalog.voice_url_segment(voice_id) is None
    assert catalog.plain_voice_id(voice_id) is None


def test_voice_url_segment_keeps_a_plain_id():
    assert catalog.voice_url_segment("a1-B_2") == "a1-B_2"


async def test_the_wait_after_a_slow_lookup_still_counts_as_slow(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(google_cloud, "AUTH_TIMEOUT", 0.05)
    auth = {"credentials": None, "failed_at": None, "slow": False}
    monkeypatch.setattr(google_cloud, "_auth", auth)
    release = threading.Event()

    def slow(**kwargs):
        release.wait(5)
        raise google_cloud.GoogleAuthError("no credentials")

    monkeypatch.setattr(google_cloud.google.auth, "default", slow)
    for _ in range(2):
        with pytest.raises(google_cloud.GoogleCloudUnavailable) as caught:
            await google_cloud.auth_headers("https://example.test")
        # Place search retries a slow lookup; only a refused one turns it off.
        assert isinstance(caught.value.__cause__, TimeoutError)
    release.set()
    for _ in range(200):
        if not auth["slow"]:
            break
        await asyncio.sleep(0.01)
    # The lookup thread ended with a refusal: now it is missing, not slow.
    with pytest.raises(google_cloud.GoogleCloudUnavailable) as caught:
        await google_cloud.auth_headers("https://example.test")
    assert not isinstance(caught.value.__cause__, TimeoutError)


# --- voice_found / elevenlabs_model_languages (the API's voice check) -------
# Status codes observed from each provider on 2026-12-02: an unknown voice is
# 404 at Cartesia and 400 with status "voice_not_found" at ElevenLabs; a bad
# key is 401 at both.


@pytest.mark.parametrize(
    ("provider", "url", "response", "expected"),
    [
        (
            "cartesia",
            "https://api.cartesia.ai/voices/v1",
            httpx.Response(200, json={"id": "v1"}),
            True,
        ),
        ("cartesia", "https://api.cartesia.ai/voices/v1", httpx.Response(404), False),
        (
            "elevenlabs",
            "https://api.elevenlabs.io/v1/voices/v1",
            httpx.Response(200, json={"voice_id": "v1"}),
            True,
        ),
        (
            "elevenlabs",
            "https://api.elevenlabs.io/v1/voices/v1",
            httpx.Response(
                400,
                json={
                    "detail": {"code": "voice_not_found", "status": "voice_not_found"}
                },
            ),
            False,
        ),
    ],
)
async def test_voice_found(provider, url, response, expected):
    with respx.mock as mock:
        mock.get(url).mock(return_value=response)
        assert await catalog.voice_found(provider, "v1", "key") is expected


@pytest.mark.parametrize(
    ("provider", "url", "response"),
    [
        ("cartesia", "https://api.cartesia.ai/voices/v1", httpx.Response(401)),
        ("cartesia", "https://api.cartesia.ai/voices/v1", httpx.Response(503)),
        ("elevenlabs", "https://api.elevenlabs.io/v1/voices/v1", httpx.Response(401)),
        (
            "elevenlabs",
            "https://api.elevenlabs.io/v1/voices/v1",
            httpx.Response(400, json={"detail": {"status": "invalid_request"}}),
        ),
        ("elevenlabs", "https://api.elevenlabs.io/v1/voices/v1", httpx.Response(400)),
    ],
)
async def test_voice_found_raises_when_the_provider_gives_no_answer(
    provider, url, response
):
    with respx.mock as mock:
        mock.get(url).mock(return_value=response)
        with pytest.raises(httpx.HTTPStatusError):
            await catalog.voice_found(provider, "v1", "key")


async def test_voice_found_never_sends_an_unexpected_id():
    with respx.mock as mock:
        assert await catalog.voice_found("cartesia", "../voices", "key") is False
        assert not mock.calls


async def test_elevenlabs_model_languages():
    catalog._model_cache.clear()
    models = [
        {
            "model_id": "m1",
            "can_do_text_to_speech": True,
            "languages": [{"language_id": "en"}, {"language_id": "fil"}],
        },
        {"model_id": "m2", "can_do_text_to_speech": False, "languages": []},
    ]
    with respx.mock as mock:
        mock.get("https://api.elevenlabs.io/v1/models").mock(
            return_value=httpx.Response(200, json=models)
        )
        assert await catalog.elevenlabs_model_languages("m1", "key") == frozenset(
            {"en", "tl"}
        )
        assert await catalog.elevenlabs_model_languages("m2", "key") == frozenset()
        assert await catalog.elevenlabs_model_languages("missing", "key") is None


async def test_elevenlabs_model_without_the_capability_field_is_unknown():
    catalog._model_cache.clear()
    with respx.mock as mock:
        mock.get("https://api.elevenlabs.io/v1/models").mock(
            return_value=httpx.Response(
                200, json=[{"model_id": "m3", "languages": [{"language_id": "en"}]}]
            )
        )
        assert await catalog.elevenlabs_model_languages("m3", "key") is None


async def test_elevenlabs_model_list_is_cached_per_key():
    catalog._model_cache.clear()
    models = [
        {
            "model_id": "m1",
            "can_do_text_to_speech": True,
            "languages": [{"language_id": "en"}],
        }
    ]
    with respx.mock as mock:
        route = mock.get("https://api.elevenlabs.io/v1/models").mock(
            return_value=httpx.Response(200, json=models)
        )
        await catalog.elevenlabs_model_languages("m1", "key")
        await catalog.elevenlabs_model_languages("m1", "key")
        assert route.call_count == 1
        await catalog.elevenlabs_model_languages("m1", "other-key")
        assert route.call_count == 2
