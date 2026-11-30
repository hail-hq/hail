from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from hailhq.core import voice_catalog as catalog
from hailhq.core.config import VoicePreference, settings


@pytest.fixture(autouse=True)
def catalogue_settings(monkeypatch):
    catalog._cache.clear()
    monkeypatch.setattr(settings, "cartesia_api_key", "cart-key")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "cartesia_voice_id", "current")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "elevenlabs_model", "test-model")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "")
    monkeypatch.setattr(settings, "voice_shortlist_preferences", {})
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
        settings,
        "voice_shortlist_preferences",
        {
            "fr": [
                VoicePreference(
                    provider="cartesia", voice_id="current", reason="British default"
                ),
                VoicePreference(
                    provider="cartesia",
                    voice_id="french",
                    reason="French listening review",
                ),
            ]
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


def test_elevenlabs_requires_both_model_and_voice_language_evidence():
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


def test_elevenlabs_tagalog_uses_the_filipino_provider_code():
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


@pytest.fixture
def no_foreign_cache():
    catalog._foreign_cache.clear()
    yield
    catalog._foreign_cache.clear()


async def test_foreign_voice_language_reports_a_voice_made_for_another_language(
    no_foreign_cache,
):
    with respx.mock as mock:
        route = mock.get("https://api.cartesia.ai/voices/custom").mock(
            return_value=httpx.Response(200, json=cart_row("custom", "en"))
        )
        assert (
            await catalog.foreign_voice_language("custom", "de", key="k", timeout=1)
            == "en"
        )
        # Cached: the same call does not ask again.
        assert (
            await catalog.foreign_voice_language("custom", "de", key="k", timeout=1)
            == "en"
        )
        assert route.call_count == 1
        assert (
            await catalog.foreign_voice_language("custom", "en", key="k", timeout=1)
            is None
        )


async def test_foreign_voice_language_counts_multilingual_accents_as_support(
    no_foreign_cache,
):
    row = cart_row(
        "multi",
        "en",
        accents=[
            {"accent": "general-american", "locale": "en-US", "is_native": True},
            {"accent": "standard-german", "locale": "de-DE", "is_native": False},
        ],
    )
    with respx.mock as mock:
        mock.get("https://api.cartesia.ai/voices/multi").mock(
            return_value=httpx.Response(200, json=row)
        )
        assert (
            await catalog.foreign_voice_language("multi", "de", key="k", timeout=1)
            is None
        )
        assert (
            await catalog.foreign_voice_language("multi", "fr", key="k", timeout=1)
            == "en"
        )


async def test_foreign_voice_language_knows_house_voices_without_asking(
    no_foreign_cache,
):
    from hailhq.core.house_voices import CARTESIA_LANGUAGE_VOICES

    with respx.mock(assert_all_called=False) as mock:
        any_request = mock.route().mock(return_value=httpx.Response(500))
        german = CARTESIA_LANGUAGE_VOICES["de"]
        assert (
            await catalog.foreign_voice_language(german, "de", key="k", timeout=1)
            is None
        )
        assert (
            await catalog.foreign_voice_language(german, "fr", key="k", timeout=1)
            == "de"
        )
        assert not any_request.called


async def test_foreign_voice_language_fails_open(no_foreign_cache):
    with respx.mock as mock:
        mock.get("https://api.cartesia.ai/voices/missing").mock(
            return_value=httpx.Response(404, json={"error": "not found"})
        )
        mock.get("https://api.cartesia.ai/voices/slow").mock(
            side_effect=httpx.ConnectTimeout("slow")
        )
        for voice in ("missing", "slow"):
            assert (
                await catalog.foreign_voice_language(voice, "de", key="k", timeout=1)
                is None
            )
    # No key: nothing to ask with.
    assert (
        await catalog.foreign_voice_language("custom", "de", key="", timeout=1) is None
    )


async def test_catalogue_default_is_the_house_voice_for_the_language():
    from hailhq.core.house_voices import CARTESIA_LANGUAGE_VOICES

    german = CARTESIA_LANGUAGE_VOICES["de"]
    with respx.mock as mock:
        mock.get("https://api.cartesia.ai/voices").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [cart_row("other", "de"), cart_row(german, "de")],
                    "has_more": False,
                },
            )
        )
        result = await catalog.voice_catalogue("de")
    assert result["default_voice"] == {"provider": "cartesia", "id": german}
    assert result["voices"][0]["id"] == german


async def test_a_voice_that_fits_is_never_asked_about_again(
    no_foreign_cache, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])
    with respx.mock as mock:
        route = mock.get("https://api.cartesia.ai/voices/fits").mock(
            return_value=httpx.Response(200, json=cart_row("fits", "de"))
        )
        for _ in range(2):
            assert (
                await catalog.foreign_voice_language("fits", "de", key="k", timeout=1)
                is None
            )
            now[0] += catalog._FOREIGN_RETRY_SECONDS + 1
        assert route.call_count == 1


async def test_foreign_voice_language_rejects_odd_input_and_retries_later(
    no_foreign_cache, monkeypatch
):
    assert (
        await catalog.foreign_voice_language([0.1, 0.2], "de", key="k", timeout=1)
        is None
    )
    now = [1000.0]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])
    with respx.mock as mock:
        route = mock.get("https://api.cartesia.ai/voices/flaky").mock(
            side_effect=httpx.ConnectTimeout("slow")
        )
        for _ in range(2):
            assert (
                await catalog.foreign_voice_language("flaky", "de", key="k", timeout=1)
                is None
            )
        assert route.call_count == 1  # a failure is not retried at once
        now[0] += catalog._FOREIGN_RETRY_SECONDS + 1
        await catalog.foreign_voice_language("flaky", "de", key="k", timeout=1)
        assert route.call_count == 2


UNSAFE_VOICE_IDS = ["../voices", "a/b", "x?y=1", "%2e%2e", "", "a" * 129]


@pytest.fixture
def requests_sent(monkeypatch):
    """Every HTTP request an httpx client tries to send. The lookups catch
    errors, so a refused request alone would not fail a test."""
    sent = []

    async def record(self, request, **kwargs):
        sent.append(str(request.url))
        raise httpx.ConnectError("blocked in test", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    return sent


@pytest.mark.parametrize("voice_id", UNSAFE_VOICE_IDS)
async def test_foreign_voice_language_sends_no_request_for_a_non_plain_id(
    voice_id, no_foreign_cache, requests_sent
):
    assert (
        await catalog.foreign_voice_language(voice_id, "de", key="k", timeout=1) is None
    )
    assert requests_sent == []


@pytest.mark.parametrize("provider", ["cartesia", "elevenlabs"])
@pytest.mark.parametrize("voice_id", UNSAFE_VOICE_IDS)
async def test_validate_voice_language_sends_no_request_for_a_non_plain_id(
    provider, voice_id, requests_sent
):
    with pytest.raises(ValueError):
        await catalog.validate_voice_language(provider, voice_id, "model-a", "k", "de")
    assert requests_sent == []


async def test_the_request_recorder_sees_a_plain_lookup(
    no_foreign_cache, requests_sent
):
    """Guards the guard: a plain id does reach the recorder."""
    await catalog.foreign_voice_language("plain-id", "de", key="k", timeout=1)
    assert requests_sent == ["https://api.cartesia.ai/voices/plain-id"]


@pytest.mark.parametrize("voice_id", UNSAFE_VOICE_IDS + [None, 7])
def test_voice_url_segment_rejects_anything_but_a_plain_id(voice_id):
    assert catalog.voice_url_segment(voice_id) is None
    assert catalog.plain_voice_id(voice_id) is None


def test_voice_url_segment_keeps_a_plain_id():
    assert catalog.voice_url_segment("a1-B_2") == "a1-B_2"
