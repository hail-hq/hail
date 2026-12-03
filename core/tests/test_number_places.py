"""Place search for local numbers: candidates, stock, the cache, the limit."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.core import number_places
from hailhq.core.carrier_offer import SEARCH_OFFERS_PER_CARRIER
from hailhq.core.schemas import NumberPlace

NEW_YORK = NumberPlace(city="New York", region="NY", label="New York, NY, USA")
BROOKLYN = NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(number_places, "_stock_cache", {})
    monkeypatch.setattr(number_places, "_slots", None)


def _guesses(monkeypatch, places: list[NumberPlace]) -> AsyncMock:
    mock = AsyncMock(return_value=places)
    monkeypatch.setattr(number_places, "google_guesses", mock)
    return mock


def _stock(in_stock: dict[tuple[str, str | None], bool], unavailable=()):
    """A discover_offers stand-in: one offer where ``in_stock`` says so."""

    async def discover(org, country, kind, capabilities, **kw):
        found = in_stock.get((kw["city"], kw["region"]), False)
        return ([object()] if found else []), list(unavailable)

    return AsyncMock(side_effect=discover)


async def test_keeps_only_places_with_stock_in_google_order(monkeypatch):
    _guesses(monkeypatch, [BROOKLYN, NEW_YORK])
    discover = _stock({("New York", "NY"): True, ("Brooklyn", "NY"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == number_places.PlaceSearch([BROOKLYN, NEW_YORK], False)
    # Google's two guesses only: "nyc" as typed is the fallback, not a third.
    assert discover.await_count == 2
    for call in discover.await_args_list:
        assert call.args[1:4] == ("US", "local", ["voice"])
        # As many as a quote search: a carrier can drop numbers after fetching.
        assert call.kwargs["count"] == SEARCH_OFFERS_PER_CARRIER
        assert call.kwargs["providers"]


async def test_place_without_stock_is_left_out(monkeypatch):
    _guesses(monkeypatch, [BROOKLYN, NEW_YORK])
    monkeypatch.setattr(
        number_places, "discover_offers", _stock({("New York", "NY"): True})
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == number_places.PlaceSearch([NEW_YORK], False)


async def test_text_as_typed_is_searched_when_google_gives_nothing(monkeypatch):
    _guesses(monkeypatch, [])
    discover = _stock({("Lisbon", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "PT", "Lisbon")

    assert found.places == [NumberPlace(city="Lisbon", region=None, label="Lisbon")]
    assert discover.await_count == 1
    assert discover.await_args.kwargs["city"] == "Lisbon"
    assert discover.await_args.kwargs["region"] is None


async def test_google_repeats_are_checked_once(monkeypatch):
    toronto = NumberPlace(city="Toronto", region="ON", label="Toronto, ON, Canada")
    _guesses(monkeypatch, [toronto, toronto.model_copy(update={"city": "TORONTO"})])
    discover = _stock({("Toronto", "ON"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "CA", "toronto")

    assert found.places == [toronto]
    assert discover.await_count == 1


async def test_at_most_five_places(monkeypatch):
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(6)
    ]
    _guesses(monkeypatch, towns)
    monkeypatch.setattr(
        number_places, "discover_offers", AsyncMock(return_value=([object()], []))
    )

    found = await number_places.find_number_places(uuid4(), "GB", "town")

    assert found.places == towns[:5]


async def test_capabilities_repeat_once(monkeypatch):
    _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    await number_places.find_number_places(
        uuid4(), "US", "nyc", ["voice", "voice", "sms"]
    )

    assert discover.await_args.args[3] == ["voice", "sms"]


# --------------------------------------------------------------------------- #
# Carrier failures: incomplete, never remembered
# --------------------------------------------------------------------------- #


async def test_carrier_error_makes_the_answer_incomplete(monkeypatch):
    _guesses(monkeypatch, [BROOKLYN, NEW_YORK])

    async def discover(org, country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            raise RuntimeError("carrier down")
        return [object()], []

    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == number_places.PlaceSearch([NEW_YORK], True)
    assert list(number_places._stock_cache) == [("US", ("voice",), "New York", "NY")]


async def test_unavailable_carrier_with_no_stock_is_incomplete_and_not_kept(
    monkeypatch,
):
    _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({}, unavailable=["didww"])
    monkeypatch.setattr(number_places, "discover_offers", discover)

    first = await number_places.find_number_places(uuid4(), "US", "nyc")
    second = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert first == second == number_places.PlaceSearch([], True)
    assert discover.await_count == 2
    assert number_places._stock_cache == {}


async def test_stock_found_despite_one_carrier_failing_is_complete(monkeypatch):
    _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True}, unavailable=["didww"])
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == number_places.PlaceSearch([NEW_YORK], False)


async def test_cancellation_is_not_swallowed(monkeypatch):
    _guesses(monkeypatch, [NEW_YORK])
    monkeypatch.setattr(
        number_places,
        "discover_offers",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        await number_places.find_number_places(uuid4(), "US", "nyc")


async def test_country_without_local_numbers_asks_nobody(monkeypatch):
    guesses = _guesses(monkeypatch, [NEW_YORK])
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_offers", discover)
    monkeypatch.setattr(
        number_places.telephony_catalog, "capabilities", lambda *a, **k: None
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == number_places.PlaceSearch([], False)
    guesses.assert_not_awaited()
    discover.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Limit on carrier checks at once
# --------------------------------------------------------------------------- #


async def test_at_most_four_carrier_checks_at_once(monkeypatch):
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(5)
    ]
    _guesses(monkeypatch, towns)
    running = 0
    most = 0

    async def discover(org, country, kind, capabilities, **kw):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return [object()], []

    monkeypatch.setattr(number_places, "discover_offers", discover)

    # Two searches at once share the one limit.
    await asyncio.gather(
        number_places.find_number_places(uuid4(), "GB", "town"),
        number_places.find_number_places(uuid4(), "GB", "town", ["sms"]),
    )

    assert most == number_places._CARRIER_CHECKS == 4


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
    assert discover.await_count == 1
    clock[0] += 599
    found = await number_places.find_number_places(org, "US", "nyc")
    assert found.places == [NEW_YORK]
    assert discover.await_count == 1
    # Other capabilities are their own answer.
    await number_places.find_number_places(org, "US", "nyc", ["sms"])
    assert discover.await_count == 2
    clock[0] += 2
    await number_places.find_number_places(org, "US", "nyc")
    assert discover.await_count == 3


async def test_cache_key_is_the_city_sent_to_the_carriers(monkeypatch):
    _guesses(monkeypatch, [])
    discover = _stock({("Lisbon", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found_upper = await number_places.find_number_places(uuid4(), "PT", "Lisbon")
    found_lower = await number_places.find_number_places(uuid4(), "PT", "lisbon")

    # "lisbon" was sent as typed and has its own answer, not "Lisbon"'s.
    assert found_upper.places and not found_lower.places
    assert [c.kwargs["city"] for c in discover.await_args_list] == ["Lisbon", "lisbon"]
    assert {k[2] for k in number_places._stock_cache} == {"Lisbon", "lisbon"}


async def test_cache_size_is_capped(monkeypatch):
    monkeypatch.setattr(number_places, "_STOCK_CACHE_MAX", 3)
    monkeypatch.setattr(number_places, "discover_offers", _stock({}))
    _guesses(monkeypatch, [])

    for text in ("ny", "nyc", "nyc ", "new"):
        await number_places.find_number_places(uuid4(), "US", text)

    assert [k[2] for k in number_places._stock_cache] == ["nyc", "nyc ", "new"]
