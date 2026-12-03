"""Place search for local numbers: candidates, stock, caches, limits."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.core import number_places
from hailhq.core.carrier_offer import SEARCH_OFFERS_PER_CARRIER
from hailhq.core.number_places import PlaceSearch, _TtlCache
from hailhq.core.schemas import NumberPlace

NEW_YORK = NumberPlace(city="New York", region="NY", label="New York, NY, USA")
BROOKLYN = NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA")
ST_LOUIS = NumberPlace(city="St. Louis", region="MO", label="St. Louis, MO, USA")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(number_places, "_stock_cache", _TtlCache(4096, 600))
    monkeypatch.setattr(number_places, "_google_cache", _TtlCache(4096, 600))
    monkeypatch.setattr(number_places, "_slots", None)


def _google(monkeypatch, places: list[NumberPlace] | None) -> AsyncMock:
    mock = AsyncMock(return_value=places)
    monkeypatch.setattr(number_places, "google_guesses", mock)
    return mock


def _stock(in_stock: dict[tuple[str, str | None], bool], unavailable=()):
    """A discover_offers stand-in: one offer where ``in_stock`` says so."""

    async def discover(org, country, kind, capabilities, **kw):
        found = in_stock.get((kw["city"], kw["region"]), False)
        return ([object()] if found else []), list(unavailable)

    return AsyncMock(side_effect=discover)


def _cities(discover: AsyncMock) -> list[str]:
    return [c.kwargs["city"] for c in discover.await_args_list]


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #


async def test_keeps_only_places_with_stock_in_google_order(monkeypatch):
    _google(monkeypatch, [BROOKLYN, NEW_YORK])
    discover = _stock({("New York", "NY"): True, ("Brooklyn", "NY"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([BROOKLYN, NEW_YORK], False)
    # A Google place has stock: "nyc" as typed is not checked.
    assert _cities(discover) == ["Brooklyn", "New York"]
    for call in discover.await_args_list:
        assert call.args[1:4] == ("US", "local", ["voice"])
        # As many as a quote search: a carrier can drop numbers after fetching.
        assert call.kwargs["count"] == SEARCH_OFFERS_PER_CARRIER
        assert call.kwargs["providers"]


async def test_place_without_stock_is_left_out(monkeypatch):
    _google(monkeypatch, [BROOKLYN, NEW_YORK])
    monkeypatch.setattr(
        number_places, "discover_offers", _stock({("New York", "NY"): True})
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], False)


@pytest.mark.parametrize(
    ("google", "incomplete"),
    [(None, True), ([], False)],
    ids=["google-failed", "no-match-or-no-key"],
)
async def test_text_as_typed_when_google_gives_no_place(
    monkeypatch, google, incomplete
):
    """A Google failure (5xx, timeout, quota) makes the answer incomplete:
    Google's places may be missing. No match, or no key, is a sure answer."""
    _google(monkeypatch, google)
    discover = _stock({("Lisbon", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "PT", "Lisbon")

    assert found == PlaceSearch(
        [NumberPlace(city="Lisbon", region=None, label="Lisbon")], incomplete
    )
    assert _cities(discover) == ["Lisbon"]
    assert discover.await_args.kwargs["region"] is None


async def test_google_failure_with_no_stock_is_incomplete(monkeypatch):
    _google(monkeypatch, None)
    monkeypatch.setattr(number_places, "discover_offers", _stock({}))

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([], True)


async def test_text_as_typed_when_no_google_place_has_stock(monkeypatch):
    """Google says "St. Louis"; the carrier lists "Saint Louis"."""
    _google(monkeypatch, [ST_LOUIS])
    discover = _stock({("Saint Louis", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "Saint Louis")

    assert found == PlaceSearch(
        [NumberPlace(city="Saint Louis", region=None, label="Saint Louis")], False
    )
    # Google's place first, then the text as typed, last.
    assert _cities(discover) == ["St. Louis", "Saint Louis"]


@pytest.mark.parametrize("typed", ["Lisbon", "lisbon", " LISBON "])
async def test_text_as_typed_is_not_checked_twice(monkeypatch, typed):
    """Google's "Lisbon" covers "lisbon" too; Google's casing goes to the
    carriers."""
    lisbon = NumberPlace(city="Lisbon", region=None, label="Lisbon, Portugal")
    _google(monkeypatch, [lisbon])
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "PT", typed.strip())

    assert found == PlaceSearch([], False)
    assert _cities(discover) == ["Lisbon"]


async def test_google_repeats_are_checked_once(monkeypatch):
    toronto = NumberPlace(city="Toronto", region="ON", label="Toronto, ON, Canada")
    _google(monkeypatch, [toronto, toronto.model_copy(update={"city": "TORONTO"})])
    discover = _stock({("Toronto", "ON"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "CA", "toronto")

    assert found.places == [toronto]
    assert discover.await_count == 1


async def test_at_most_five_places(monkeypatch):
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(6)
    ]
    _google(monkeypatch, towns)
    monkeypatch.setattr(
        number_places, "discover_offers", AsyncMock(return_value=([object()], []))
    )

    found = await number_places.find_number_places(uuid4(), "GB", "town")

    assert found.places == towns[:5]


async def test_capabilities_repeat_once(monkeypatch):
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    await number_places.find_number_places(
        uuid4(), "US", "nyc", ["voice", "voice", "sms"]
    )

    assert discover.await_args.args[3] == ["voice", "sms"]


async def test_country_without_local_numbers_asks_nobody(monkeypatch):
    google = _google(monkeypatch, [NEW_YORK])
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_offers", discover)
    monkeypatch.setattr(
        number_places.telephony_catalog, "capabilities", lambda *a, **k: None
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([], False)
    google.assert_not_awaited()
    discover.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Carrier failures: incomplete, never remembered
# --------------------------------------------------------------------------- #


async def test_carrier_error_makes_the_answer_incomplete(monkeypatch):
    _google(monkeypatch, [BROOKLYN, NEW_YORK])

    async def discover(org, country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            raise RuntimeError("carrier down")
        return [object()], []

    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], True)
    assert number_places._stock_cache.stored_keys() == [
        ("US", ("voice",), "New York", "NY")
    ]


async def test_unavailable_carrier_with_no_stock_is_incomplete_and_not_kept(
    monkeypatch,
):
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({}, unavailable=["didww"])
    monkeypatch.setattr(number_places, "discover_offers", discover)

    first = await number_places.find_number_places(uuid4(), "US", "nyc")
    second = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert first == second == PlaceSearch([], True)
    # New York, then "nyc" as typed, both times: nothing was kept.
    assert _cities(discover) == ["New York", "nyc"] * 2
    assert number_places._stock_cache.stored_keys() == []


async def test_stock_found_despite_one_carrier_failing_is_complete(monkeypatch):
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True}, unavailable=["didww"])
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], False)


async def test_cancellation_is_not_swallowed(monkeypatch):
    _google(monkeypatch, [NEW_YORK])
    monkeypatch.setattr(
        number_places,
        "discover_offers",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        await number_places.find_number_places(uuid4(), "US", "nyc")
    # The slot was given back.
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS


# --------------------------------------------------------------------------- #
# Limit on carrier checks at once, with a deadline
# --------------------------------------------------------------------------- #


async def test_carrier_checks_at_once_are_capped_per_process(monkeypatch):
    monkeypatch.setattr(number_places, "_CARRIER_CHECKS", 3)
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(5)
    ]
    _google(monkeypatch, towns)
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

    # Two searches at once share the one limit, and both finish in time.
    found = await asyncio.gather(
        number_places.find_number_places(uuid4(), "GB", "town"),
        number_places.find_number_places(uuid4(), "GB", "town", ["sms"]),
    )

    assert most == 3
    assert [f.places for f in found] == [towns, towns]
    assert not any(f.incomplete for f in found)


async def test_one_search_never_waits_on_itself(monkeypatch):
    """Five slow places, one person: all five are checked at once and all
    come back."""
    assert number_places._CARRIER_CHECKS > number_places.MAX_PLACES + 1
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(5)
    ]
    _google(monkeypatch, towns)
    running = 0
    most = 0

    async def discover(org, country, kind, capabilities, **kw):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.2)
        running -= 1
        return [object()], []

    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "GB", "town")

    assert found == PlaceSearch(towns, False)
    assert most == 5


async def test_checks_not_done_by_the_deadline_are_incomplete(monkeypatch):
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 0.05)
    _google(monkeypatch, [BROOKLYN, NEW_YORK])
    cancelled = []

    async def discover(org, country, kind, capabilities, **kw):
        if kw["city"] == "New York":
            return [object()], []
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(kw["city"])
            raise
        return [object()], []

    monkeypatch.setattr(number_places, "discover_offers", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    # New York answered; Brooklyn ran out of time, was stopped, and is not kept.
    assert found == PlaceSearch([NEW_YORK], True)
    assert cancelled == ["Brooklyn"]
    assert number_places._stock_cache.stored_keys() == [
        ("US", ("voice",), "New York", "NY")
    ]
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS


# --------------------------------------------------------------------------- #
# Caches
# --------------------------------------------------------------------------- #


async def test_stock_answer_is_kept_for_ten_minutes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(number_places, "_now", lambda: clock[0])
    _google(monkeypatch, [NEW_YORK])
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
    _google(monkeypatch, [])
    discover = _stock({("Lisbon", None): True})
    monkeypatch.setattr(number_places, "discover_offers", discover)

    found_upper = await number_places.find_number_places(uuid4(), "PT", "Lisbon")
    found_lower = await number_places.find_number_places(uuid4(), "PT", "lisbon")

    # "lisbon" was sent as typed and has its own answer, not "Lisbon"'s.
    assert found_upper.places and not found_lower.places
    assert _cities(discover) == ["Lisbon", "lisbon"]
    assert {k[2] for k in number_places._stock_cache.stored_keys()} == {
        "Lisbon",
        "lisbon",
    }


async def test_google_answer_is_kept_for_ten_minutes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(number_places, "_now", lambda: clock[0])
    google = _google(monkeypatch, [NEW_YORK])
    monkeypatch.setattr(
        number_places, "discover_offers", _stock({("New York", "NY"): True})
    )

    await number_places.find_number_places(uuid4(), "US", "nyc")
    # Same text in other case and spacing, another workspace: one Google call.
    await number_places.find_number_places(uuid4(), "US", " NYC ")
    assert google.await_count == 1
    # Another country is its own answer.
    await number_places.find_number_places(uuid4(), "CA", "nyc")
    assert google.await_count == 2
    clock[0] += 601
    await number_places.find_number_places(uuid4(), "US", "nyc")
    assert google.await_count == 3


async def test_failed_google_answer_is_not_kept(monkeypatch):
    google = _google(monkeypatch, None)
    monkeypatch.setattr(number_places, "discover_offers", _stock({}))

    await number_places.find_number_places(uuid4(), "US", "nyc")
    await number_places.find_number_places(uuid4(), "US", "nyc")

    assert google.await_count == 2
    assert number_places._google_cache.stored_keys() == []


def test_ttl_cache_drops_the_oldest_and_expired_entries():
    cache: _TtlCache[str, bool] = _TtlCache(max_size=3, ttl=10)
    for i, key in enumerate(["a", "b", "c", "d"]):
        cache.put(key, False, now=float(i))
    # Full: the oldest went first. A falsy value still counts as a hit.
    assert cache.stored_keys() == ["b", "c", "d"]
    assert cache.get("b", now=4) == (False,)
    # Storing again moves a key to the end, with a new expiry.
    cache.put("b", True, now=5)
    assert cache.stored_keys() == ["c", "d", "b"]
    # Expired entries at the front are swept on the next store.
    cache.put("e", True, now=13.5)
    assert cache.stored_keys() == ["b", "e"]
    assert cache.get("b", now=15) is None
    assert cache.stored_keys() == ["e"]
