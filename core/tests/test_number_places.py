"""Place search for numbers: Google's guesses, the text as typed, stock."""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from hailhq.core import number_places
from hailhq.core.config import settings
from hailhq.core.schemas import NumberPlace


def _suggestion(main: str, secondary: str | None, full: str) -> dict:
    fmt: dict = {"mainText": {"text": main}}
    if secondary is not None:
        fmt["secondaryText"] = {"text": secondary}
    return {"placePrediction": {"text": {"text": full}, "structuredFormat": fmt}}


def _google(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(number_places, "_stock_cache", {})
    monkeypatch.setattr(number_places, "_warned_no_key", False)
    monkeypatch.setattr(settings, "google_api_key", "test-key")


# --------------------------------------------------------------------------- #
# Google
# --------------------------------------------------------------------------- #


async def test_google_us_guess_has_its_state():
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
        places = await number_places.google_guesses("nyc", "US", client=client)

    assert places == [
        NumberPlace(city="New York", region="NY", label="New York, NY, USA"),
        NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA"),
        NumberPlace(city="Manhattan", region="NY", label="Manhattan, NY, USA"),
    ]
    assert sent["url"] == "https://places.googleapis.com/v1/places:autocomplete"
    assert sent["key"] == "test-key"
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


async def test_google_gb_guess_has_no_region():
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
        places = await number_places.google_guesses("manc", "GB", client=client)

    assert places == [
        NumberPlace(city="Manchester", region=None, label="Manchester, UK"),
        NumberPlace(city="Salford", region=None, label="Salford"),
    ]


async def test_google_skips_a_bad_suggestion_and_keeps_the_rest():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    {"queryPrediction": {"text": {"text": "pizza"}}},
                    {"placePrediction": {"structuredFormat": {"mainText": None}}},
                    _suggestion("", "ON, Canada", "ON, Canada"),
                    _suggestion("Toronto", "ON, Canada", "Toronto, ON, Canada"),
                ]
            },
        )

    async with _google(handler) as client:
        places = await number_places.google_guesses("tor", "CA", client=client)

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
    ],
    ids=["403", "500", "bad-json", "wrong-shape"],
)
async def test_google_failure_gives_no_guesses(respond, caplog):
    async with _google(respond) as client:
        assert await number_places.google_guesses("nyc", "US", client=client) == []


async def test_google_timeout_gives_no_guesses(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with _google(handler) as client:
        assert await number_places.google_guesses("nyc", "US", client=client) == []
    assert "Google autocomplete failed" in caplog.text


async def test_no_key_asks_nobody(monkeypatch, caplog):
    monkeypatch.setattr(settings, "google_api_key", "")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Google must not be called without a key")

    async with _google(handler) as client:
        assert await number_places.google_guesses("nyc", "US", client=client) == []
        assert await number_places.google_guesses("nyc", "US", client=client) == []
    # Once per process, not once per keystroke.
    assert caplog.text.count("GOOGLE_API_KEY is not set") == 1


# --------------------------------------------------------------------------- #
# Candidates and stock
# --------------------------------------------------------------------------- #


def _stock(in_stock: dict[tuple[str, str | None], bool], unavailable=()):
    """A discover_offers stand-in: one offer where ``in_stock`` says so."""

    async def discover(org, country, kind, capabilities, **kw):
        found = in_stock.get((kw["city"], kw["region"]), False)
        return ([object()] if found else []), list(unavailable)

    return AsyncMock(side_effect=discover)


def _guesses(monkeypatch, places: list[NumberPlace]) -> AsyncMock:
    mock = AsyncMock(return_value=places)
    monkeypatch.setattr(number_places, "google_guesses", mock)
    return mock


NEW_YORK = NumberPlace(city="New York", region="NY", label="New York, NY, USA")
BROOKLYN = NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA")


async def test_keeps_only_places_with_stock_in_google_order(monkeypatch):
    _guesses(monkeypatch, [BROOKLYN, NEW_YORK])
    discover = _stock({("New York", "NY"): True, ("Brooklyn", "NY"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    places = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert places == [BROOKLYN, NEW_YORK]
    # Google's two guesses and "nyc" as typed, one offer each, voice by default.
    assert discover.await_count == 3
    for call in discover.await_args_list:
        assert call.args[1:4] == ("US", "local", ["voice"])
        assert call.kwargs["count"] == 1
        assert call.kwargs["providers"]


async def test_place_without_stock_is_left_out(monkeypatch):
    _guesses(monkeypatch, [BROOKLYN, NEW_YORK])
    monkeypatch.setattr(
        number_places, "discover_offers", _stock({("New York", "NY"): True})
    )

    assert await number_places.find_number_places(uuid4(), "US", "nyc") == [NEW_YORK]


async def test_text_as_typed_is_searched_without_google(monkeypatch):
    monkeypatch.setattr(settings, "google_api_key", "")
    discover = _stock({("Lisbon", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    places = await number_places.find_number_places(uuid4(), "PT", "Lisbon")

    assert places == [NumberPlace(city="Lisbon", region=None, label="Lisbon")]
    assert discover.await_args.kwargs["city"] == "Lisbon"
    assert discover.await_args.kwargs["region"] is None


async def test_text_as_typed_is_not_repeated_when_google_names_it(monkeypatch):
    toronto = NumberPlace(city="Toronto", region="ON", label="Toronto, ON, Canada")
    _guesses(monkeypatch, [toronto, toronto])
    discover = _stock({("Toronto", "ON"): True, ("toronto", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    places = await number_places.find_number_places(uuid4(), "CA", "toronto")

    assert places == [toronto]
    assert discover.await_count == 1


async def test_at_most_five_places(monkeypatch):
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(5)
    ]
    _guesses(monkeypatch, towns)
    monkeypatch.setattr(
        number_places,
        "discover_offers",
        AsyncMock(return_value=([object()], [])),
    )

    places = await number_places.find_number_places(uuid4(), "GB", "town")

    assert places == towns


async def test_carrier_failure_counts_as_no_stock(monkeypatch):
    _guesses(monkeypatch, [BROOKLYN, NEW_YORK])

    async def discover(org, country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            raise RuntimeError("carrier down")
        return ([object()] if kw["city"] == "New York" else []), []

    monkeypatch.setattr(number_places, "discover_offers", discover)

    assert await number_places.find_number_places(uuid4(), "US", "nyc") == [NEW_YORK]


async def test_cancellation_is_not_swallowed(monkeypatch):
    _guesses(monkeypatch, [NEW_YORK])
    monkeypatch.setattr(
        number_places,
        "discover_offers",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        await number_places.find_number_places(uuid4(), "US", "nyc")


async def test_country_without_that_number_type_asks_no_carrier(monkeypatch):
    guesses = _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_offers", discover)
    monkeypatch.setattr(
        number_places.telephony_catalog, "capabilities", lambda *a, **k: None
    )

    assert await number_places.find_number_places(uuid4(), "US", "nyc") == []
    guesses.assert_not_awaited()
    discover.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #


async def test_stock_answer_is_kept_for_ten_minutes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(number_places, "_now", lambda: clock[0])
    _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)
    org = uuid4()

    await number_places.find_number_places(org, "US", "nyc")
    assert discover.await_count == 2  # New York, and "nyc" as typed
    clock[0] += 599
    assert await number_places.find_number_places(org, "US", "nyc") == [NEW_YORK]
    assert discover.await_count == 2
    # Another number type or capability is its own answer.
    await number_places.find_number_places(org, "US", "nyc", "local", ["sms"])
    assert discover.await_count == 4
    clock[0] += 2
    await number_places.find_number_places(org, "US", "nyc")
    assert discover.await_count == 6


async def test_no_stock_after_a_carrier_outage_is_not_kept(monkeypatch):
    _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({}, unavailable=["twilio"])
    monkeypatch.setattr(number_places, "discover_offers", discover)

    await number_places.find_number_places(uuid4(), "US", "nyc")
    await number_places.find_number_places(uuid4(), "US", "nyc")

    assert discover.await_count == 4
    assert number_places._stock_cache == {}


async def test_cache_size_is_capped(monkeypatch):
    monkeypatch.setattr(number_places, "_STOCK_CACHE_MAX", 3)
    monkeypatch.setattr(number_places, "discover_offers", _stock({}))
    monkeypatch.setattr(settings, "google_api_key", "")

    for text in ("n", "ny", "nyc", "nyc ", "new"):
        await number_places.find_number_places(uuid4(), "US", text)

    assert len(number_places._stock_cache) == 3
    assert [k[3] for k in number_places._stock_cache] == ["nyc", "nyc ", "new"]
