"""Places with local numbers in stock, from what a person typed.

Carriers search by the exact city name they list ("New York"), so a
nickname ("NYC") or a borough finds nothing. Google Places Autocomplete
(``hailhq.core.providers.places.google``) turns what was typed into real
place names; a live carrier check then keeps only the places where Hail has
a local number in stock. ``GET /numbers/places`` serves it, and a client
sends a place's ``city`` and ``region`` to ``POST /numbers/quotes``.

Only local numbers belong to a city, so the search is for local numbers.
Google is optional: when it gives no places (no key, Places API (New) off,
any failure, or no match), the text as typed is checked as an exact city
name, as ``POST /numbers/quotes`` does.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import NamedTuple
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
# The same city's stock is asked once per 10 minutes, not on every keystroke.
STOCK_TTL_SECONDS = 600.0
# Typed text can add entries: cap the memory used.
_STOCK_CACHE_MAX = 4096
# At most this many stock checks ask the carriers at once, per process, so
# people typing fast cannot flood them.
_CARRIER_CHECKS = 4
# (country, capabilities, city as sent to the carriers, region)
#   -> (expires at, in stock)
_StockKey = tuple[str, tuple[str, ...], str, str | None]
_stock_cache: dict[_StockKey, tuple[float, bool]] = {}
_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


class PlaceSearch(NamedTuple):
    places: list[NumberPlace]
    # True when a carrier did not answer for a place that showed no stock:
    # that place may have numbers, so the list may be short. Try again.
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


def _candidates(guesses: list[NumberPlace], query: str) -> list[NumberPlace]:
    """Google's guesses without repeats. With none, the text as typed, as an
    exact city name."""
    if not guesses:
        return [NumberPlace(city=query, region=None, label=query)]
    seen: set[tuple[str, str | None]] = set()
    unique: list[NumberPlace] = []
    for place in guesses:
        key = (place.city.lower(), place.region)
        if key not in seen:
            seen.add(key)
            unique.append(place)
    return unique


def _remember(key: _StockKey, in_stock: bool, now: float) -> None:
    if len(_stock_cache) >= _STOCK_CACHE_MAX:
        for old in [k for k, (expires, _) in _stock_cache.items() if expires <= now]:
            del _stock_cache[old]
    while len(_stock_cache) >= _STOCK_CACHE_MAX:
        # Oldest first: dicts keep insertion order.
        del _stock_cache[next(iter(_stock_cache))]
    _stock_cache[key] = (now + STOCK_TTL_SECONDS, in_stock)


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
    key: _StockKey = (
        country,
        tuple(sorted(capabilities)),
        place.city,
        place.region,
    )
    hit = _stock_cache.get(key)
    if hit is not None and hit[0] > _now():
        return _Stock(hit[1], False)
    try:
        async with _carrier_slots():
            offers, unavailable = await discover_offers(
                org,
                country,
                _KIND,
                capabilities,
                providers=providers,
                city=place.city,
                region=place.region,
                # The same count as a quote search: a carrier drops numbers
                # it cannot sell after it fetches them (DIDWW), so one is
                # too few to tell "none in stock".
                count=SEARCH_OFFERS_PER_CARRIER,
            )
    except Exception:
        logger.warning(
            "number place search: stock check failed: country=%s",
            country,
            exc_info=True,
        )
        return _Stock(False, True)
    found = bool(offers)
    if found or not unavailable:
        _remember(key, found, _now())
    return _Stock(found, not found and bool(unavailable))


async def find_number_places(
    org: UUID,
    country: str,
    query: str,
    capabilities: list[str] | None = None,
) -> PlaceSearch:
    """Up to ``MAX_PLACES`` places in ``country`` that match ``query`` and
    have a local number with ``capabilities`` in stock, in Google's order.
    ``country`` is an upper-case code the caller checked."""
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
    candidates = _candidates(await google_guesses(query, country), query)
    checks = await asyncio.gather(
        *(
            _in_stock(org, country, capabilities, providers, place)
            for place in candidates
        )
    )
    return PlaceSearch(
        places=[p for p, c in zip(candidates, checks) if c.found][:MAX_PLACES],
        incomplete=any(c.incomplete for c in checks),
    )
