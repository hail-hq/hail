"""Google Places Autocomplete (New): parsing and failing open."""

import asyncio
import json

import httpx
import pytest
from hailhq.core.config import settings
from hailhq.core.providers.places import google
from hailhq.core.schemas import NumberPlace


def _suggestion(
    main: str, secondary: str | None, full: str, types: list[str] | None = None
) -> dict:
    fmt: dict = {"mainText": {"text": main}}
    if secondary is not None:
        fmt["secondaryText"] = {"text": secondary}
    prediction: dict = {"text": {"text": full}, "structuredFormat": fmt}
    if types is not None:
        prediction["types"] = types
    return {"placePrediction": prediction}


def _google(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(google, "_warned_no_key", False)
    monkeypatch.setattr(settings, "google_cloud_api_key", "test-key")


async def test_us_guess_has_its_state():
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["url"] = str(request.url)
        sent["key"] = request.headers["X-Goog-Api-Key"]
        sent["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    _suggestion("New York", "NY, USA", "New York, NY, USA"),
                    _suggestion("Brooklyn", "Brooklyn, NY, USA", "Brooklyn, NY, USA"),
                    _suggestion("Manhattan", "New York, NY, USA", "Manhattan, NY, USA"),
                ]
            },
        )

    async with _google(handler) as client:
        places = await google.google_guesses("nyc", "US", client=client)

    assert places == [
        NumberPlace(city="New York", region="NY", label="New York, NY, USA"),
        NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA"),
        NumberPlace(city="Manhattan", region="NY", label="Manhattan, NY, USA"),
    ]
    assert sent["url"] == "https://places.googleapis.com/v1/places:autocomplete"
    assert sent["key"] == "test-key"
    # No sessionToken: it would not lower the bill (module docstring).
    assert sent["body"] == {
        "input": "nyc",
        "includedRegionCodes": ["us"],
        "includedPrimaryTypes": [
            "locality",
            "sublocality",
            "postal_town",
            "administrative_area_level_3",
        ],
        "languageCode": "en",
    }


async def test_gb_guess_has_no_region():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["includedRegionCodes"] == ["gb"]
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    _suggestion("Manchester", "UK", "Manchester, UK"),
                    # No secondary text: still a place.
                    _suggestion("Salford", None, "Salford"),
                ]
            },
        )

    async with _google(handler) as client:
        places = await google.google_guesses("manc", "GB", client=client)

    assert places == [
        NumberPlace(city="Manchester", region=None, label="Manchester, UK"),
        NumberPlace(city="Salford", region=None, label="Salford"),
    ]


async def test_bad_suggestion_is_skipped_and_the_rest_kept():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    {"queryPrediction": {"text": {"text": "pizza"}}},
                    {"placePrediction": {"structuredFormat": {"mainText": None}}},
                    _suggestion("", "ON, Canada", "ON, Canada"),
                    _suggestion("x" * 65, "ON, Canada", "too long"),
                    _suggestion("Toronto", "ON, Canada", "Toronto, ON, Canada"),
                ]
            },
        )

    async with _google(handler) as client:
        places = await google.google_guesses("tor", "CA", client=client)

    assert places == [
        NumberPlace(city="Toronto", region="ON", label="Toronto, ON, Canada")
    ]


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(403, json={"error": {"status": "DENIED"}}),
        lambda request: httpx.Response(500),
        lambda request: httpx.Response(200, content=b"not json"),
        lambda request: httpx.Response(200, json=["not", "an", "object"]),
        lambda request: httpx.Response(200, json={"suggestions": "odd"}),
    ],
    ids=["403", "500", "bad-json", "wrong-shape", "odd-suggestions"],
)
async def test_failure_gives_no_places(respond):
    async with _google(respond) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None


async def test_timeout_gives_no_places(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with _google(handler) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None
    assert "Google autocomplete failed" in caplog.text


async def test_no_key_asks_nobody_and_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(settings, "google_cloud_api_key", "")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Google must not be called without a key")

    async with _google(handler) as client:
        # Not a failure: exact city names only.
        assert await google.google_guesses("nyc", "US", client=client) == []
        assert await google.google_guesses("nyc", "US", client=client) == []
    assert caplog.text.count("GOOGLE_CLOUD_API_KEY is not set") == 1


@pytest.mark.parametrize("answer", [{}, {"suggestions": []}])
async def test_no_match_is_an_empty_list_not_a_failure(answer):
    async with _google(lambda request: httpx.Response(200, json=answer)) as client:
        assert await google.google_guesses("zzzz", "US", client=client) == []


async def test_city_part_is_searched_as_its_parent_city():
    """Carriers list Brooklyn's numbers under New York: the city sent to
    them is the parent city, and the label still names the borough."""
    sublocality = ["sublocality_level_1", "sublocality", "political"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    _suggestion(
                        "Brooklyn",
                        "New York, NY, USA",
                        "Brooklyn, New York, NY, USA",
                        sublocality,
                    ),
                    # Google names no parent city here ("NY, USA") and the
                    # answer has no other field for it: the name stays, and
                    # the stock check leaves it out if carriers list nothing.
                    _suggestion("Bronx", "NY, USA", "Bronx, NY, USA", sublocality),
                    _suggestion(
                        "Camden Town",
                        "London, UK",
                        "Camden Town, London, UK",
                        sublocality,
                    ),
                    # A city keeps its own name.
                    _suggestion(
                        "Yonkers",
                        "NY, USA",
                        "Yonkers, NY, USA",
                        ["locality", "political"],
                    ),
                ]
            },
        )

    async with _google(handler) as client:
        us = await google.google_guesses("bro", "US", client=client)
        gb = await google.google_guesses("camden", "GB", client=client)

    assert us[0] == NumberPlace(
        city="New York", region="NY", label="Brooklyn, New York, NY, USA"
    )
    assert us[1] == NumberPlace(city="Bronx", region="NY", label="Bronx, NY, USA")
    assert us[3] == NumberPlace(city="Yonkers", region="NY", label="Yonkers, NY, USA")
    assert gb[2] == NumberPlace(
        city="London", region=None, label="Camden Town, London, UK"
    )


async def test_whole_call_has_one_deadline(monkeypatch, caplog):
    """httpx times each step on its own; the whole call still ends on time."""
    monkeypatch.setattr(google, "_TOTAL_SECONDS", 0.05)

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    loop = asyncio.get_running_loop()
    started = loop.time()
    async with _google(handler) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None
    assert loop.time() - started < 0.5
    assert "Google autocomplete failed (TimeoutError)" in caplog.text
