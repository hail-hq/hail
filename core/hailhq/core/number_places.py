"""Places with local numbers in stock, from what a person typed.

Carriers search by the exact city name they list ("New York"), so a
nickname ("NYC") or a borough finds nothing. Google Places Autocomplete
(``hailhq.core.providers.places.google``) turns what was typed into real
place names; a live carrier check then keeps only the places where Hail has
a local number in stock. ``GET /numbers/places`` serves it, and a client
sends a place's ``city`` and ``region`` to ``POST /numbers/quotes``.

Only local numbers belong to a city, so the search is for local numbers.
When none of Google's places has stock (or Google gives none: no key,
Places API (New) off, a failure, no match), the text as typed is checked
as an exact city name too, as ``POST /numbers/quotes`` does: a carrier can
list a city under another spelling ("Saint Louis" for "St. Louis").

The answer is ``incomplete`` when Google failed or a place could not be
checked in time: the list may be short. No key is not a failure.

Load stays bounded while people type: Google answers and stock answers are
kept for 10 minutes, at most 16 stock checks ask the carriers at once per
process, and one search gives all its checks 8 seconds in total.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Generic, NamedTuple, TypeVar
from uuid import UUID

from hailhq.core import telephony_catalog
from hailhq.core.carrier_offer import SEARCH_OFFERS_PER_CARRIER
from hailhq.core.number_offers import PROVIDERS, discover_offers
from hailhq.core.providers.places.google import google_guesses
from hailhq.core.schemas import NumberPlace

logger = logging.getLogger(__name__)

__all__ = ["MAX_PLACES", "PlaceSearch", "find_number_places"]

MAX_PLACES = 5
# Only local numbers belong to a city.
_KIND = "local"
# Google and stock answers are kept this long, so typing the same text
# again does not ask again.
CACHE_TTL_SECONDS = 600.0
# Typed text can add entries: cap the memory each cache uses.
_CACHE_MAX = 4096
# At most this many stock checks ask the carriers at once, per process, so
# people typing fast cannot flood them. Well above the checks one search
# makes (MAX_PLACES Google places plus the text as typed), so one search
# never waits on itself.
_CARRIER_CHECKS = 16
# All of one search's stock checks share this many seconds, waiting for a
# slot included. A place not checked by then is left out, and the answer is
# incomplete, so requests do not queue under load.
_CHECK_DEADLINE_SECONDS = 8.0

K = TypeVar("K")
V = TypeVar("V")


class _TtlCache(Generic[K, V]):
    """A size-capped cache where every entry lives ``ttl`` seconds. Entries
    are kept in the order they were stored, which is also the order they
    expire, so dropping the oldest and sweeping expired ones from the front
    is O(1) per entry."""

    def __init__(self, max_size: int, ttl: float) -> None:
        self.max_size = max_size
        self.ttl = ttl
        self._items: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K, now: float) -> tuple[V] | None:
        """``(value,)`` while fresh, else None (a stored value can be falsy)."""
        entry = self._items.get(key)
        if entry is None:
            return None
        if entry[0] <= now:
            del self._items[key]
            return None
        return (entry[1],)

    def put(self, key: K, value: V, now: float) -> None:
        self._items.pop(key, None)
        self._items[key] = (now + self.ttl, value)
        # Expired entries are at the front: drop them, then the oldest while
        # the cache is too big.
        while self._items and next(iter(self._items.values()))[0] <= now:
            self._items.popitem(last=False)
        while len(self._items) > self.max_size:
            self._items.popitem(last=False)

    def stored_keys(self) -> list[K]:
        return list(self._items)


# (country, capabilities, city as sent to the carriers, region) -> in stock
_stock_cache: _TtlCache[tuple[str, tuple[str, ...], str, str | None], bool] = _TtlCache(
    _CACHE_MAX, CACHE_TTL_SECONDS
)
# (country, typed text in lower case with single spaces) -> Google's places
_google_cache: _TtlCache[tuple[str, str], list[NumberPlace]] = _TtlCache(
    _CACHE_MAX, CACHE_TTL_SECONDS
)
_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


class PlaceSearch(NamedTuple):
    places: list[NumberPlace]
    # True when Google failed, or a place that showed no stock could not be
    # checked in full (a carrier did not answer, or the search ran out of
    # time): the list may be short. Try again.
    incomplete: bool


class _Stock(NamedTuple):
    found: bool
    incomplete: bool


def _now() -> float:
    return time.monotonic()


def _carrier_slots() -> asyncio.Semaphore:
    """The per-process limit on stock checks, for the running event loop
    (a semaphore belongs to one loop)."""
    global _slots
    loop = asyncio.get_running_loop()
    if _slots is None or _slots[0] is not loop:
        _slots = (loop, asyncio.Semaphore(_CARRIER_CHECKS))
    return _slots[1]


def _normal(text: str) -> str:
    """Lower case with single spaces: " New  York" and "new york" match."""
    return " ".join(text.lower().split())


async def _guesses(query: str, country: str) -> tuple[list[NumberPlace], bool]:
    """Google's places for ``query`` and whether Google failed, from the
    cache when Google answered the same text in the last 10 minutes. A
    failed answer is not kept."""
    key = (country, _normal(query))
    hit = _google_cache.get(key, _now())
    if hit is not None:
        return hit[0], False
    places = await google_guesses(query, country)
    if places is None:
        return [], True
    _google_cache.put(key, places, _now())
    return places, False


def _unique(places: list[NumberPlace]) -> list[NumberPlace]:
    seen: set[tuple[str, str | None]] = set()
    unique: list[NumberPlace] = []
    for place in places:
        key = (place.city.lower(), place.region)
        if key not in seen:
            seen.add(key)
            unique.append(place)
    return unique


async def _in_stock(
    org: UUID,
    country: str,
    capabilities: list[str],
    providers: list[str],
    place: NumberPlace,
) -> _Stock:
    """Whether some carrier has a local number in this place. A carrier that
    fails makes "no stock" incomplete; such an answer is not remembered, so
    the next search asks again."""
    key = (country, tuple(sorted(capabilities)), place.city, place.region)
    hit = _stock_cache.get(key, _now())
    if hit is not None:
        return _Stock(hit[0], False)
    slots = _carrier_slots()
    await slots.acquire()
    try:
        offers, unavailable = await discover_offers(
            org,
            country,
            _KIND,
            capabilities,
            providers=providers,
            city=place.city,
            region=place.region,
            # The same count as a quote search: a carrier drops numbers it
            # cannot sell after it fetches them (DIDWW), so one is too few
            # to tell "none in stock".
            count=SEARCH_OFFERS_PER_CARRIER,
        )
    except Exception:
        logger.warning(
            "number place search: stock check failed: country=%s",
            country,
            exc_info=True,
        )
        return _Stock(False, True)
    finally:
        slots.release()
    found = bool(offers)
    if found or not unavailable:
        _stock_cache.put(key, found, _now())
    return _Stock(found, not found and bool(unavailable))


async def find_number_places(
    org: UUID,
    country: str,
    query: str,
    capabilities: list[str] | None = None,
) -> PlaceSearch:
    """Up to ``MAX_PLACES`` places in ``country`` that match ``query`` and
    have a local number with ``capabilities`` in stock, in Google's order.
    When none of Google's places has stock, the text as typed is checked as
    an exact city name. ``country`` is an upper-case code the caller
    checked."""
    capabilities = list(dict.fromkeys(capabilities or ["voice"]))
    # The same carriers POST /numbers/quotes asks: those whose own catalog
    # lists local numbers here, so a place shown here has offers there too.
    providers = [
        p
        for p in PROVIDERS
        if telephony_catalog.capabilities(country, _KIND, p) is not None
    ]
    if not providers:
        return PlaceSearch([], False)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CHECK_DEADLINE_SECONDS

    async def check(places: list[NumberPlace]) -> list[_Stock]:
        """Checks ``places`` at once. One not done by the search's deadline
        is cancelled and counts as unchecked."""
        tasks = [
            asyncio.ensure_future(
                _in_stock(org, country, capabilities, providers, place)
            )
            for place in places
        ]
        if not tasks:
            return []
        try:
            done, _ = await asyncio.wait(tasks, timeout=max(deadline - loop.time(), 0))
        finally:
            late = [t for t in tasks if not t.done()]
            for task in late:
                task.cancel()
            if late:
                await asyncio.gather(*late, return_exceptions=True)
        if len(done) < len(tasks):
            logger.warning(
                "number place search: %d stock checks ran out of time: country=%s",
                len(tasks) - len(done),
                country,
            )
        # A check that raised (cancellation) raises here.
        return [t.result() if t in done else _Stock(False, True) for t in tasks]

    guesses, google_failed = await _guesses(query, country)
    candidates = _unique(guesses)
    checks = await check(candidates)
    # The exact text as typed, unless a place already checked is that same
    # city with no region (in any case or spacing). It goes to the carriers
    # as typed.
    typed_city = _normal(query)
    if not any(c.found for c in checks) and not any(
        _normal(c.city) == typed_city and c.region is None for c in candidates
    ):
        typed = NumberPlace(city=query, region=None, label=query)
        candidates.append(typed)
        checks += await check([typed])
    return PlaceSearch(
        places=[p for p, c in zip(candidates, checks) if c.found][:MAX_PLACES],
        incomplete=google_failed or any(c.incomplete for c in checks),
    )
