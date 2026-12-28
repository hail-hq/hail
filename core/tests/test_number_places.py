"""Place search for local numbers: candidates, stock, caches, limits."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.core import number_places
from hailhq.core.carrier_offer import SEARCH_OFFERS_PER_CARRIER
from hailhq.core.number_places import PlaceSearch, _TtlCache
from hailhq.core.providers.places.google import GoogleCity, GooglePlace
from hailhq.core.schemas import NumberPlace

NEW_YORK = NumberPlace(city="New York", region="NY", label="New York, NY, USA")
BROOKLYN = NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA")
ST_LOUIS = NumberPlace(city="St. Louis", region="MO", label="St. Louis, MO, USA")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(number_places, "_stock_cache", _TtlCache(4096, 600))
    monkeypatch.setattr(number_places, "_google_cache", _TtlCache(4096, 600))
    monkeypatch.setattr(number_places, "_city_cache", _TtlCache(4096, 600))
    monkeypatch.setattr(number_places, "_no_city_cache", _TtlCache(4096, 60))
    monkeypatch.setattr(number_places, "_slots", None)


def _google(
    monkeypatch, places: list[NumberPlace] | None, ids: list[str | None] | None = None
) -> AsyncMock:
    answer = (
        None
        if places is None
        else [GooglePlace(p, ids[i] if ids else None) for i, p in enumerate(places)]
    )
    mock = AsyncMock(return_value=answer)
    monkeypatch.setattr(number_places, "google_guesses", mock)
    return mock


def _stock(in_stock: dict[tuple[str, str | None], bool], unavailable=()):
    """A discover_stock stand-in: one number, in the region asked for, where
    ``in_stock`` says so."""

    async def discover(country, kind, capabilities, **kw):
        found = in_stock.get((kw["city"], kw["region"]), False)
        return ([kw["region"]] if found else []), list(unavailable)

    return AsyncMock(side_effect=discover)


def _cities(discover: AsyncMock) -> list[str]:
    return [c.kwargs["city"] for c in discover.await_args_list]


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #


async def test_keeps_only_places_with_stock_in_google_order(monkeypatch):
    _google(monkeypatch, [BROOKLYN, NEW_YORK])
    discover = _stock({("New York", "NY"): True, ("Brooklyn", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([BROOKLYN, NEW_YORK], False)
    # A Google place has stock: "nyc" as typed is not checked.
    assert _cities(discover) == ["Brooklyn", "New York"]
    for call in discover.await_args_list:
        # Voice and SMS by default, as quote_numbers asks.
        assert call.args[0:3] == ("US", "local", ["voice", "sms"])
        # As many as a quote search: a carrier can drop numbers after fetching.
        assert call.kwargs["count"] == SEARCH_OFFERS_PER_CARRIER
        assert call.kwargs["providers"]


async def test_place_without_stock_is_left_out(monkeypatch):
    _google(monkeypatch, [BROOKLYN, NEW_YORK])
    monkeypatch.setattr(
        number_places, "discover_stock", _stock({("New York", "NY"): True})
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
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "PT", "Lisbon")

    assert found == PlaceSearch(
        [NumberPlace(city="Lisbon", region=None, label="Lisbon")], incomplete
    )
    assert _cities(discover) == ["Lisbon"]
    assert discover.await_args.kwargs["region"] is None


async def test_google_failure_with_no_stock_is_incomplete(monkeypatch):
    _google(monkeypatch, None)
    monkeypatch.setattr(number_places, "discover_stock", _stock({}))

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([], True)


async def test_text_as_typed_when_no_google_place_has_stock(monkeypatch):
    """Google says "St. Louis"; the carrier lists "Saint Louis"."""
    _google(monkeypatch, [ST_LOUIS])

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "Saint Louis":
            return ["MO"], []
        return [], []

    discover = AsyncMock(side_effect=discover)
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "Saint Louis")

    assert found == PlaceSearch(
        [NumberPlace(city="Saint Louis", region="MO", label="Saint Louis, MO")],
        False,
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
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "PT", typed.strip())

    assert found == PlaceSearch([], False)
    assert _cities(discover) == ["Lisbon"]


async def test_google_repeats_are_checked_once(monkeypatch):
    toronto = NumberPlace(city="Toronto", region="ON", label="Toronto, ON, Canada")
    _google(monkeypatch, [toronto, toronto.model_copy(update={"city": "TORONTO"})])
    discover = _stock({("Toronto", "ON"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "CA", "toronto")

    assert found.places == [toronto]
    assert discover.await_count == 1


async def test_at_most_five_places(monkeypatch):
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(6)
    ]
    _google(monkeypatch, towns)
    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(return_value=([None], []))
    )

    found = await number_places.find_number_places(uuid4(), "GB", "town")

    assert found.places == towns[:5]


async def test_capabilities_repeat_once(monkeypatch):
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    await number_places.find_number_places(
        uuid4(), "US", "nyc", ["voice", "voice", "sms"]
    )

    assert discover.await_args.args[2] == ["voice", "sms"]


async def test_country_without_local_numbers_asks_nobody(monkeypatch):
    google = _google(monkeypatch, [NEW_YORK])
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_stock", discover)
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

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            raise RuntimeError("carrier down")
        return [None], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], True)
    assert number_places._stock_cache.stored_keys() == [
        ("US", ("sms", "voice"), "New York", "NY")
    ]


async def test_unavailable_carrier_with_no_stock_is_incomplete_and_not_kept(
    monkeypatch,
):
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({}, unavailable=["didww"])
    monkeypatch.setattr(number_places, "discover_stock", discover)

    first = await number_places.find_number_places(uuid4(), "US", "nyc")
    second = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert first == second == PlaceSearch([], True)
    # New York, then the typed text ("Nyc"), both times: nothing was kept.
    assert _cities(discover) == ["New York", "Nyc"] * 2
    assert number_places._stock_cache.stored_keys() == []


async def test_stock_found_in_a_set_region_with_one_carrier_failing_is_complete(
    monkeypatch,
):
    """The place has its region already: a failed carrier cannot change the
    answer, so it is complete and kept."""
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True}, unavailable=["didww"])
    monkeypatch.setattr(number_places, "discover_stock", discover)

    first = await number_places.find_number_places(uuid4(), "US", "nyc")
    second = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert first == second == PlaceSearch([NEW_YORK], False)
    assert discover.await_count == 1


async def test_stock_found_with_no_region_and_one_carrier_failing_is_incomplete(
    monkeypatch,
):
    """With no region yet, the failed carrier may have numbers in other
    states: the answer is incomplete and not kept, so the next search asks
    again."""
    _google(monkeypatch, [])
    discover = AsyncMock(return_value=(["TX"], ["didww"]))
    monkeypatch.setattr(number_places, "discover_stock", discover)

    first = await number_places.find_number_places(uuid4(), "US", "Austin")
    second = await number_places.find_number_places(uuid4(), "US", "Austin")

    austin = NumberPlace(city="Austin", region="TX", label="Austin, TX")
    assert first == second == PlaceSearch([austin], True)
    assert discover.await_count == 2
    assert number_places._stock_cache.stored_keys() == []


async def test_a_check_cancelled_under_it_is_unchecked(monkeypatch):
    """discover_stock re-raises a carrier call's CancelledError: that place
    is unchecked, and the search still answers."""
    _google(monkeypatch, [BROOKLYN, NEW_YORK])

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            raise asyncio.CancelledError()
        return ["NY"], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], True)
    # The slot was given back.
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS


async def test_a_cancelled_search_is_cancelled(monkeypatch):
    _google(monkeypatch, [NEW_YORK])
    asking = asyncio.Event()
    finish = asyncio.Event()

    async def discover(country, kind, capabilities, **kw):
        asking.set()
        await finish.wait()
        return ["NY"], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    search = asyncio.ensure_future(
        number_places.find_number_places(uuid4(), "US", "nyc")
    )
    await asking.wait()
    search.cancel()
    with pytest.raises(asyncio.CancelledError):
        await search
    # The carrier call runs on and keeps its slot until it ends.
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS - 1
    finish.set()
    while number_places._unwaited:
        await asyncio.sleep(0)
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS
    assert number_places._stock_cache.stored_keys() == [
        ("US", ("sms", "voice"), "New York", "NY")
    ]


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

    async def discover(country, kind, capabilities, **kw):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return [None], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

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

    async def discover(country, kind, capabilities, **kw):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.2)
        running -= 1
        return [None], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "GB", "town")

    assert found == PlaceSearch(towns, False)
    assert most == 5


async def test_checks_not_done_by_the_deadline_are_incomplete(monkeypatch):
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 0.05)
    _google(monkeypatch, [BROOKLYN, NEW_YORK])
    finish = asyncio.Event()

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            await finish.wait()
        return ["NY"], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    # New York answered; the search stopped waiting for Brooklyn.
    assert found == PlaceSearch([NEW_YORK], True)
    # Brooklyn's carrier call is not stopped: it keeps its slot to the end,
    # then its answer is kept for the next search.
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS - 1
    finish.set()
    while number_places._unwaited:
        await asyncio.sleep(0)
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS
    assert ("US", ("sms", "voice"), "Brooklyn", "NY") in (
        number_places._stock_cache.stored_keys()
    )


async def test_the_slot_cap_holds_when_searches_stop_waiting(monkeypatch):
    """A search that stops waiting does not free slots its carrier calls
    still use: the next search waits for them instead of going past the
    cap."""
    monkeypatch.setattr(number_places, "_CARRIER_CHECKS", 2)
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 0.02)
    monkeypatch.setattr(number_places, "_TYPED_DEADLINE_SECONDS", 0.02)
    towns = [
        NumberPlace(city=f"Town {i}", region=None, label=f"Town {i}") for i in range(5)
    ]
    _google(monkeypatch, towns)
    running = 0
    most = 0

    async def discover(country, kind, capabilities, **kw):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.1)
        running -= 1
        return [None], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    first = await number_places.find_number_places(uuid4(), "GB", "town")
    # Both slots are still in use by the first search's carrier calls.
    assert running == 2
    second = await number_places.find_number_places(uuid4(), "GB", "town", ["sms"])
    while number_places._unwaited:
        await asyncio.sleep(0.01)

    assert most == 2
    assert first.incomplete and second.incomplete
    assert number_places._carrier_slots()._value == 2


async def test_a_slow_google_does_not_use_the_checks_time(monkeypatch):
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 0.1)

    async def slow_google(query, country):
        await asyncio.sleep(0.15)
        return [GooglePlace(NEW_YORK, None)]

    monkeypatch.setattr(number_places, "google_guesses", slow_google)

    async def discover(country, kind, capabilities, **kw):
        await asyncio.sleep(0.05)
        return ["NY"], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], False)


# --------------------------------------------------------------------------- #
# Regions for places found by the text as typed
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("google", "city"),
    [
        # Typed all in lower case, Google gives no place: title case.
        ([], "Austin"),
        # Google knows the name: its casing is used.
        (
            [NumberPlace(city="Austin", region="TX", label="Austin, TX, USA")],
            "Austin",
        ),
    ],
    ids=["typed-lower-case", "google-casing"],
)
async def test_typed_text_in_the_us_gets_one_place_per_state(monkeypatch, google, city):
    _google(monkeypatch, google)

    async def discover(country, kind, capabilities, **kw):
        if kw["region"] is not None:
            return [], []
        # Numbers with no region and from two states: one place per state.
        return ["TX", "MN", "TX", None], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "austin")

    assert found == PlaceSearch(
        [
            NumberPlace(city=city, region="MN", label=f"{city}, MN"),
            NumberPlace(city=city, region="TX", label=f"{city}, TX"),
        ],
        False,
    )


async def test_typed_text_with_no_offer_region_keeps_none(monkeypatch):
    _google(monkeypatch, [])
    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(return_value=([None], []))
    )

    found = await number_places.find_number_places(uuid4(), "GB", "Leeds")

    assert found.places == [NumberPlace(city="Leeds", region=None, label="Leeds")]


@pytest.mark.parametrize("country", ["US", "CA"])
async def test_us_or_canada_place_with_no_known_region_keeps_none(monkeypatch, country):
    """A quote takes a city alone: the place stays, with no region."""
    _google(monkeypatch, [])
    monkeypatch.setattr(
        number_places,
        "discover_stock",
        AsyncMock(return_value=([None, "ZZ"], [])),
    )

    found = await number_places.find_number_places(uuid4(), country, "Springfield")

    springfield = NumberPlace(city="Springfield", region=None, label="Springfield")
    assert found == PlaceSearch([springfield], False)


async def test_one_place_per_state_stops_at_five(monkeypatch):
    _google(monkeypatch, [])
    states = ["AL", "AZ", "CA", "FL", "GA", "OR", "TX"]
    monkeypatch.setattr(
        number_places,
        "discover_stock",
        AsyncMock(return_value=(list(states), [])),
    )

    found = await number_places.find_number_places(uuid4(), "US", "Springfield")

    assert [p.region for p in found.places] == states[:5]


async def test_typed_text_has_its_own_time(monkeypatch):
    """The first round used all its time; the text as typed still gets
    checked in its own few seconds."""
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(number_places, "_TYPED_DEADLINE_SECONDS", 0.5)
    _google(monkeypatch, [BROOKLYN])
    finish = asyncio.Event()

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            await finish.wait()
            return [], []
        await asyncio.sleep(0.05)
        return ["NY"], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")
    finish.set()

    assert found == PlaceSearch(
        [NumberPlace(city="Nyc", region="NY", label="Nyc, NY")], True
    )


async def test_cached_answer_is_read_even_with_no_time_left(monkeypatch):
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 0)
    monkeypatch.setattr(number_places, "_TYPED_DEADLINE_SECONDS", 0)
    _google(monkeypatch, [NEW_YORK])
    number_places._stock_cache.put(
        ("US", ("sms", "voice"), "New York", "NY"),
        frozenset({"NY"}),
        number_places._now(),
    )
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], False)
    discover.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Caches
# --------------------------------------------------------------------------- #


async def test_stock_answer_is_kept_for_ten_minutes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(number_places, "_now", lambda: clock[0])
    _google(monkeypatch, [NEW_YORK])
    discover = _stock({("New York", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)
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
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found_upper = await number_places.find_number_places(uuid4(), "PT", "Lisbon")
    found_lower = await number_places.find_number_places(uuid4(), "PT", "lisbon")

    # "lisbon" is sent as "Lisbon", so the second search reads the first
    # one's answer.
    assert found_upper.places == found_lower.places != []
    assert _cities(discover) == ["Lisbon"]
    assert {k[2] for k in number_places._stock_cache.stored_keys()} == {"Lisbon"}


async def test_google_answer_is_kept_for_ten_minutes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(number_places, "_now", lambda: clock[0])
    google = _google(monkeypatch, [NEW_YORK])
    monkeypatch.setattr(
        number_places, "discover_stock", _stock({("New York", "NY"): True})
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
    monkeypatch.setattr(number_places, "discover_stock", _stock({}))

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


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ("lee's summit", "Lee's Summit"),
        ("winston-salem", "Winston-Salem"),
        ("LISBON", "Lisbon"),
        ("NYC", "NYC"),
        ("Saint  Louis", "Saint Louis"),
    ],
)
async def test_typed_text_name_is_the_name_the_carriers_get(monkeypatch, typed, shown):
    """Text in one case becomes a name; mixed case keeps its letters. The
    carriers are asked for the name that comes back."""
    _google(monkeypatch, [])
    discover = AsyncMock(return_value=([None], []))
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "GB", typed)

    assert found.places == [NumberPlace(city=shown, region=None, label=shown)]
    assert _cities(discover) == [shown]


# --------------------------------------------------------------------------- #
# A place Google names by the nickname typed
# --------------------------------------------------------------------------- #

NYC = NumberPlace(city="NYC", region="NY", label="NYC, NY, USA")
KINGDOM = NumberPlace(city="Kingdom", region="NY", label="Kingdom, NY, USA")


async def test_nickname_place_is_checked_as_its_real_city(monkeypatch):
    """Google answers "nyc" with a place named "NYC", which carriers do not
    list: its real city from Place Details is checked instead, in its place
    in the list."""
    _google(monkeypatch, [NYC, KINGDOM], ids=["nyc-id", "kingdom-id"])
    city = AsyncMock(return_value=GoogleCity("New York", False))
    monkeypatch.setattr(number_places, "google_city", city)
    discover = _stock({("New York", "NY"): True, ("Kingdom", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    # Kingdom is a loose guess Google adds for "nyc": it is not shown.
    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="NYC, NY, USA")], False
    )
    city.assert_awaited_once_with("nyc-id")
    # Kingdom is a loose guess after the echo: no carrier is asked about it.
    assert "Kingdom" not in _cities(discover)


async def test_loose_guesses_after_an_echo_are_dropped(monkeypatch):
    """Google's first place only repeats "nyc": the places after it that do
    not hold the typed text are guesses. They are not checked or shown, even
    when the real city has no stock."""
    fire_island = NumberPlace(
        city="Fire Island", region="NY", label="Fire Island, NY, USA"
    )
    _google(monkeypatch, [NYC, fire_island], ids=["nyc-id", "fire-id"])
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("New York", False)),
    )
    discover = _stock({("Fire Island", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([], False)
    assert "Fire Island" not in _cities(discover)


async def test_places_after_a_real_first_place_all_stay(monkeypatch):
    """Google's first place is a real one ("New Orleans" for "nola"): every
    place stays, matching or not."""
    new_orleans = NumberPlace(
        city="New Orleans", region="LA", label="New Orleans, LA, USA"
    )
    nolanville = NumberPlace(
        city="Nolanville", region="TX", label="Nolanville, TX, USA"
    )
    _google(monkeypatch, [new_orleans, nolanville])
    monkeypatch.setattr(
        number_places,
        "discover_stock",
        _stock({("New Orleans", "LA"): True, ("Nolanville", "TX"): True}),
    )

    found = await number_places.find_number_places(uuid4(), "US", "nola")

    assert found == PlaceSearch([new_orleans, nolanville], False)


async def test_a_matching_place_after_an_echo_stays(monkeypatch):
    """A place whose own name holds the typed word stays after an echo: the
    borough labeled "Brooklyn, New York" after an echo of "brooklyn"."""
    echo = NumberPlace(city="Brooklyn", region=None, label="Brooklyn")
    borough = NumberPlace(
        city="New York", region="NY", label="Brooklyn, New York, NY, USA"
    )
    _google(monkeypatch, [echo, borough, KINGDOM], ids=["echo-id", "boro-id", "k-id"])
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("New York", False)),
    )
    discover = _stock({("New York", "NY"): True, ("Kingdom", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "brooklyn")

    # The echo's real city (New York, no region) has no stock here.
    assert found == PlaceSearch([borough], False)
    assert "Kingdom" not in _cities(discover)


async def test_an_echo_compares_without_case_or_spacing(monkeypatch):
    """ "  Nyc " still finds Google's "NYC" an echo, so its guesses go."""
    _google(monkeypatch, [NYC, KINGDOM], ids=["nyc-id", "kingdom-id"])
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("New York", False)),
    )
    discover = _stock({("New York", "NY"): True, ("Kingdom", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "  Nyc ")

    assert found.places == [
        NumberPlace(city="New York", region="NY", label="NYC, NY, USA")
    ]


async def test_loose_guesses_stay_when_nothing_matches(monkeypatch):
    """A typo matches no name: Google's guesses are all there is."""
    chicago = NumberPlace(city="Chicago", region="IL", label="Chicago, IL, USA")
    _google(monkeypatch, [chicago])
    monkeypatch.setattr(
        number_places, "discover_stock", _stock({("Chicago", "IL"): True})
    )

    found = await number_places.find_number_places(uuid4(), "US", "chicgo")

    assert found == PlaceSearch([chicago], False)


@pytest.mark.parametrize(
    ("typed", "name", "label", "matches"),
    [
        ("nyc", "NYC", "NYC, NY, USA", True),
        ("new y", "New York", "New York, NY, USA", True),
        ("york", "New York", "New York, NY, USA", True),
        ("san jose", "San José", "San José, CA, USA", True),
        ("  NEW   york ", "New York", "New York, NY, USA", True),
        ("winston salem", "Winston-Salem", "Winston-Salem, NC, USA", True),
        ("st louis", "St. Louis", "St. Louis, MO, USA", True),
        ("coeur d alene", "Coeur d'Alene", "Coeur d'Alene, ID, USA", True),
        ("lodz", "Łódź", "Łódź, Poland", True),
        ("diyarbakir", "Diyarbakır", "Diyarbakır, Türkiye", True),
        ("brooklyn", "New York", "Brooklyn, New York, NY, USA", True),
        ("nyc", "Kingdom", "Kingdom, NY, USA", False),
        # The label's region and country are not names.
        ("ny", "Kingdom", "Kingdom, NY, USA", False),
        ("ork", "New York", "New York, NY, USA", False),
        ("", "New York", "New York, NY, USA", False),
    ],
)
def test_a_place_matches_typed_text_at_the_start_of_a_word(typed, name, label, matches):
    place = NumberPlace(city=name, region=None, label=label)
    assert number_places._matches(place, typed) is matches


async def test_real_city_is_asked_once_per_ten_minutes(monkeypatch):
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    city = AsyncMock(return_value=GoogleCity("New York", False))
    monkeypatch.setattr(number_places, "google_city", city)
    monkeypatch.setattr(
        number_places, "discover_stock", _stock({("New York", "NY"): True})
    )
    monkeypatch.setattr(number_places, "_stock_cache", _TtlCache(0, 600))

    await number_places.find_number_places(uuid4(), "US", "nyc")
    await number_places.find_number_places(uuid4(), "US", "nyc")

    assert city.await_count == 1


PAWLING = NumberPlace(city="Pawling", region="NY", label="Kingdom, NY, USA")


async def test_place_with_stock_keeps_its_slot(monkeypatch):
    """The real city is asked for at once, but a place with stock keeps its
    slot: the real city's answer is dropped."""
    _google(monkeypatch, [KINGDOM], ids=["kingdom-id"])
    city = AsyncMock(return_value=GoogleCity("Pawling", False))
    monkeypatch.setattr(number_places, "google_city", city)
    discover = _stock({("Kingdom", "NY"): True, ("Pawling", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "kingdom")

    assert found == PlaceSearch([KINGDOM], False)
    city.assert_awaited_once_with("kingdom-id")
    assert PAWLING not in found.places
    # Its stock is now kept: a search that still asks a carrier about
    # another place asks Google for no city, even with no city kept.
    monkeypatch.setattr(number_places, "_city_cache", _TtlCache(4096, 600))
    monkeypatch.setattr(number_places, "_google_cache", _TtlCache(4096, 600))
    _google(monkeypatch, [KINGDOM, BROOKLYN], ids=["kingdom-id", "brooklyn-id"])
    again = await number_places.find_number_places(uuid4(), "US", "kingdom")
    assert again == found
    city.assert_awaited_once_with("kingdom-id")


async def test_failed_real_city_of_a_place_with_stock_is_not_incomplete(
    monkeypatch,
):
    """The lookup ran only in case the place had no stock: a Google failure
    there does not make a full answer incomplete."""
    _google(monkeypatch, [KINGDOM], ids=["kingdom-id"])
    monkeypatch.setattr(
        number_places, "google_city", AsyncMock(return_value=GoogleCity(None, True))
    )
    monkeypatch.setattr(
        number_places, "discover_stock", _stock({("Kingdom", "NY"): True})
    )

    found = await number_places.find_number_places(uuid4(), "US", "kingdom")

    assert found == PlaceSearch([KINGDOM], False)


async def test_real_city_is_checked_before_the_first_round_ends(monkeypatch):
    """The first round's check of "NYC" ends only once the real city's
    check has started: the real city does not wait for the first round."""
    monkeypatch.setattr(number_places, "_CHECK_DEADLINE_SECONDS", 1.0)
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    real_checked = asyncio.Event()
    city = AsyncMock(return_value=GoogleCity("New York", False))
    monkeypatch.setattr(number_places, "google_city", city)

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "NYC":
            await real_checked.wait()
            return [], []
        real_checked.set()
        return [kw["region"]], []

    discover = AsyncMock(side_effect=discover)
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="NYC, NY, USA")], False
    )
    assert sorted(_cities(discover)) == ["NYC", "New York"]


async def test_real_city_still_checking_after_the_first_round_is_waited_for(
    monkeypatch,
):
    """The real city's check, started next to the first round, still has
    the few late seconds after that round ends: a slow carrier there does
    not lose the real city."""
    # The real city's check takes longer than the late seconds counted
    # from its start, but ends within them counted from the round's end.
    monkeypatch.setattr(number_places, "_TYPED_DEADLINE_SECONDS", 1.0)
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    city = AsyncMock(return_value=GoogleCity("New York", False))
    monkeypatch.setattr(number_places, "google_city", city)

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "NYC":
            await asyncio.sleep(1.0)
            return [], []
        await asyncio.sleep(1.5)
        return [kw["region"]], []

    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(side_effect=discover)
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="NYC, NY, USA")], False
    )


async def test_slow_google_city_still_leaves_the_late_seconds(monkeypatch):
    """The round ends at once, Google takes a while to name the real city:
    its check still gets the late seconds after Google answers."""
    monkeypatch.setattr(number_places, "_TYPED_DEADLINE_SECONDS", 1.0)
    _google(monkeypatch, [NYC], ids=["nyc-id"])

    async def slow_city(place_id):
        await asyncio.sleep(0.8)
        return GoogleCity("New York", False)

    monkeypatch.setattr(number_places, "google_city", AsyncMock(side_effect=slow_city))

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "NYC":
            return [], []
        await asyncio.sleep(0.5)
        return [kw["region"]], []

    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(side_effect=discover)
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="NYC, NY, USA")], False
    )


async def test_failed_early_real_city_gives_an_incomplete_answer(monkeypatch):
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    monkeypatch.setattr(
        number_places, "_real_city", AsyncMock(side_effect=RuntimeError("boom"))
    )
    monkeypatch.setattr(number_places, "discover_stock", _stock({}))

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([], True)


async def test_real_city_not_done_in_the_late_seconds_is_incomplete(monkeypatch):
    monkeypatch.setattr(number_places, "_TYPED_DEADLINE_SECONDS", 0.05)
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    city = AsyncMock(return_value=GoogleCity("New York", False))
    monkeypatch.setattr(number_places, "google_city", city)

    async def discover(country, kind, capabilities, **kw):
        if kw["city"] == "NYC":
            return [], []
        await asyncio.sleep(0.5)
        return [kw["region"]], []

    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(side_effect=discover)
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([], True)
    if number_places._unwaited:
        await asyncio.wait(list(number_places._unwaited), timeout=2)
    assert not number_places._unwaited


async def test_a_later_place_needing_its_city_is_asked_after_the_checks(
    monkeypatch,
):
    """Only the first such place is looked up at once. When it has stock and
    a later one has none, the later one's city is asked for afterwards."""
    nyc_two = NumberPlace(city="nyc", region="NJ", label="nyc, NJ, USA")
    _google(monkeypatch, [NYC, nyc_two], ids=["nyc-id", "nyc-nj-id"])
    city = AsyncMock(
        side_effect=lambda place_id: GoogleCity(
            "New York" if place_id == "nyc-id" else "Jersey City", False
        )
    )
    monkeypatch.setattr(number_places, "google_city", city)
    discover = _stock({("NYC", "NY"): True, ("Jersey City", "NJ"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch(
        [NYC, NumberPlace(city="Jersey City", region="NJ", label="nyc, NJ, USA")],
        False,
    )
    assert [c.args[0] for c in city.await_args_list] == ["nyc-id", "nyc-nj-id"]


async def test_a_cancelled_search_stops_the_real_city_lookup(monkeypatch):
    """Cancelled while Google is still naming the real city: the lookup is
    stopped, and only checks already asking a carrier run on."""
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    asking = asyncio.Event()
    google_waits = asyncio.Event()
    lookup_stopped = asyncio.Event()

    async def slow_city(place_id):
        google_waits.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            lookup_stopped.set()
            raise

    monkeypatch.setattr(number_places, "google_city", slow_city)
    # The search stops waiting for Google's name before its checks start.
    monkeypatch.setattr(number_places, "_NAME_WAIT_SECONDS", 0.05)
    finish = asyncio.Event()

    async def discover(country, kind, capabilities, **kw):
        asking.set()
        await finish.wait()
        return [], []

    monkeypatch.setattr(number_places, "discover_stock", discover)

    search = asyncio.ensure_future(
        number_places.find_number_places(uuid4(), "US", "nyc")
    )
    await asking.wait()
    await google_waits.wait()
    search.cancel()
    with pytest.raises(asyncio.CancelledError):
        await search
    assert lookup_stopped.is_set()
    # The first round's carrier call runs on and keeps its slot to the end.
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS - 1
    finish.set()
    while number_places._unwaited:
        await asyncio.sleep(0)
    assert number_places._carrier_slots()._value == number_places._CARRIER_CHECKS


async def test_place_search_asks_no_prices_or_rules(monkeypatch):
    """The real discover_stock, down to each carrier: only the inventory
    search runs, never the offers path (prices, rules)."""
    _google(monkeypatch, [NEW_YORK])
    voice = "hailhq.core.providers.voice"
    stock = {
        name: AsyncMock(return_value=["NY"] if name == "twilio" else [])
        for name in ("twilio", "telnyx", "didww")
    }
    for name in ("twilio", "telnyx", "didww"):
        monkeypatch.setattr(f"{voice}.{name}.{name}_stock", stock[name])
        monkeypatch.setattr(
            f"{voice}.{name}.{name}_offers",
            AsyncMock(side_effect=AssertionError("offers must not be asked")),
        )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([NEW_YORK], False)
    asked = [name for name, mock in stock.items() if mock.await_count]
    assert asked
    for name in asked:
        kwargs = stock[name].await_args.kwargs
        assert (kwargs["city"], kwargs["region"]) == ("New York", "NY")
        assert kwargs["count"] == SEARCH_OFFERS_PER_CARRIER


async def test_no_real_city_falls_back_to_the_typed_text(monkeypatch):
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    city = AsyncMock(return_value=GoogleCity(None, False))
    monkeypatch.setattr(number_places, "google_city", city)
    discover = _stock({})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")
    again = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == again == PlaceSearch([], False)
    # The typed text goes as Google wrote it, and "no city" is kept.
    assert _cities(discover) == ["NYC", "NYC"]
    assert city.await_count == 1


async def test_failed_real_city_lookup_is_incomplete_and_not_kept(monkeypatch):
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    city = AsyncMock(return_value=GoogleCity(None, True))
    monkeypatch.setattr(number_places, "google_city", city)
    monkeypatch.setattr(number_places, "discover_stock", _stock({}))

    first = await number_places.find_number_places(uuid4(), "US", "nyc")
    second = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert first == second == PlaceSearch([], True)
    assert city.await_count == 2


async def test_city_part_with_no_named_city_is_checked_as_its_city(monkeypatch):
    """Google gives Brooklyn as "NY, USA" with no city: the city Google puts
    it in is checked, and the label still names Brooklyn."""
    brooklyn = NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA")
    answer = [GooglePlace(brooklyn, "brooklyn-id", needs_city=True)]
    monkeypatch.setattr(number_places, "google_guesses", AsyncMock(return_value=answer))
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("New York", False)),
    )
    monkeypatch.setattr(
        number_places, "discover_stock", _stock({("New York", "NY"): True})
    )

    found = await number_places.find_number_places(uuid4(), "US", "brooklyn ny")

    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="Brooklyn, NY, USA")],
        False,
    )


async def test_no_city_answer_is_kept_one_minute(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(number_places, "_now", lambda: clock[0])
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    city = AsyncMock(return_value=GoogleCity(None, False))
    monkeypatch.setattr(number_places, "google_city", city)
    monkeypatch.setattr(number_places, "discover_stock", _stock({}))
    monkeypatch.setattr(number_places, "_stock_cache", _TtlCache(0, 600))
    monkeypatch.setattr(number_places, "_google_cache", _TtlCache(0, 600))

    await number_places.find_number_places(uuid4(), "US", "nyc")
    clock[0] += 59
    await number_places.find_number_places(uuid4(), "US", "nyc")
    assert city.await_count == 1
    clock[0] += 2
    await number_places.find_number_places(uuid4(), "US", "nyc")
    assert city.await_count == 2


async def test_a_real_town_typed_by_its_name_keeps_every_place(monkeypatch):
    """Google names the same town for a place that repeats what was typed:
    it is a real town, not a nickname, so no place is dropped."""
    mt = NumberPlace(city="Mt Pleasant", region="MI", label="Mt Pleasant, MI, USA")
    mount = NumberPlace(
        city="Mount Pleasant", region="SC", label="Mount Pleasant, SC, USA"
    )
    _google(monkeypatch, [mt, mount], ids=["mt-id", "mount-id"])
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("Mt Pleasant", False)),
    )
    discover = _stock({("Mount Pleasant", "SC"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "mt pleasant")

    assert found == PlaceSearch([mount], False)


async def test_an_echo_with_no_place_id_keeps_every_place(monkeypatch):
    """With no place id, Google cannot name a real city: nothing is
    dropped."""
    _google(monkeypatch, [NYC, KINGDOM])
    discover = _stock({("Kingdom", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch([KINGDOM], False)


async def test_an_unfinished_echo_check_still_gets_its_real_city(monkeypatch):
    """The echo's own check did not finish, but its real city has stock:
    the real city takes its slot."""
    _google(monkeypatch, [NYC], ids=["nyc-id"])
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("New York", False)),
    )

    async def unfinished(country, kind, capabilities, **kw):
        if kw["city"] == "NYC":
            return [], ["telnyx"]
        return [kw["region"]], []

    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(side_effect=unfinished)
    )

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="NYC, NY, USA")], False
    )


async def test_a_slow_google_name_is_asked_once_and_still_used(monkeypatch):
    """Google names the real city after the short wait: the checks start
    without it, its lookup is not asked again, and the real city still
    takes the echo's slot."""
    monkeypatch.setattr(number_places, "_NAME_WAIT_SECONDS", 0.05)
    _google(monkeypatch, [NYC, KINGDOM], ids=["nyc-id", "kingdom-id"])

    async def slow_city(place_id):
        await asyncio.sleep(0.2)
        return GoogleCity("New York", False)

    city = AsyncMock(side_effect=slow_city)
    monkeypatch.setattr(number_places, "google_city", city)
    discover = _stock({("New York", "NY"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(uuid4(), "US", "nyc")

    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="NYC, NY, USA")], False
    )
    assert city.await_count == 1


async def test_an_unfinished_city_part_check_gets_its_city_and_stays_incomplete(
    monkeypatch,
):
    """A city part ("brookl" gives Brooklyn) whose own check did not finish
    still gets its real city; with no stock there, the answer says it may
    be short."""
    part = NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA")
    monkeypatch.setattr(
        number_places,
        "google_guesses",
        AsyncMock(return_value=[GooglePlace(part, "part-id", needs_city=True)]),
    )
    monkeypatch.setattr(
        number_places,
        "google_city",
        AsyncMock(return_value=GoogleCity("New York", False)),
    )

    async def unfinished(country, kind, capabilities, **kw):
        if kw["city"] == "Brooklyn":
            return [], ["telnyx"]
        return ([kw["region"]] if found_there else []), []

    monkeypatch.setattr(
        number_places, "discover_stock", AsyncMock(side_effect=unfinished)
    )

    found_there = True
    found = await number_places.find_number_places(uuid4(), "US", "brookl")
    assert found == PlaceSearch(
        [NumberPlace(city="New York", region="NY", label="Brooklyn, NY, USA")], False
    )

    found_there = False
    monkeypatch.setattr(number_places, "_stock_cache", _TtlCache(4096, 600))
    found = await number_places.find_number_places(uuid4(), "US", "brookl")
    assert found == PlaceSearch([], True)


# --------------------------------------------------------------------------- #
# Without the stock check
# --------------------------------------------------------------------------- #


async def test_without_stock_no_carrier_is_asked(monkeypatch):
    google = _google(monkeypatch, [ST_LOUIS, NEW_YORK, ST_LOUIS], ["a", "b", "a"])
    real_city = AsyncMock()
    monkeypatch.setattr(number_places, "google_city", real_city)
    discover = _stock({("St. Louis", "MO"): True})
    monkeypatch.setattr(number_places, "discover_stock", discover)

    found = await number_places.find_number_places(
        uuid4(), "US", "St. Louis", stock=False
    )

    assert found == PlaceSearch([ST_LOUIS, NEW_YORK], False)
    discover.assert_not_awaited()
    real_city.assert_not_awaited()
    # Google's answer is kept for the full search that follows.
    full = await number_places.find_number_places(uuid4(), "US", "st. louis")
    assert full == PlaceSearch([ST_LOUIS], False)
    google.assert_awaited_once()


async def test_without_stock_a_part_with_no_city_named_is_left_out(monkeypatch):
    part = GooglePlace(BROOKLYN, "id", needs_city=True)
    monkeypatch.setattr(
        number_places,
        "google_guesses",
        AsyncMock(return_value=[part, GooglePlace(NEW_YORK, "ny")]),
    )
    found = await number_places.find_number_places(
        uuid4(), "US", "brooklyn", stock=False
    )
    assert found == PlaceSearch([NEW_YORK], False)


async def test_without_stock_a_google_failure_is_incomplete(monkeypatch):
    _google(monkeypatch, None)
    found = await number_places.find_number_places(uuid4(), "US", "nyc", stock=False)
    assert found == PlaceSearch([], True)
