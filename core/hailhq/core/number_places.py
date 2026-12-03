"""Places with numbers in stock, from what a person typed.

Carriers search by the exact city name they list ("New York"), so a
nickname ("NYC") or a borough finds nothing. Google Places Autocomplete
turns what was typed into real place names; a live carrier check then keeps
only the places where Hail has a number in stock. ``GET /numbers/places``
serves it, and a client sends a place's ``city`` and ``region`` to
``POST /numbers/quotes``.

Google is optional: without ``GOOGLE_API_KEY`` (or with Places API (New)
off on its Google Cloud project), or on any Google failure, the text as
typed is checked as an exact city name, as ``POST /numbers/quotes`` does.
"""

from __future__ import annotations

import asyncio
import logging
import time
from uuid import UUID

import httpx
from hailhq.core import telephony_catalog
from hailhq.core.config import settings
from hailhq.core.number_offers import PROVIDERS, discover_offers
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NumberPlace, NumberType

logger = logging.getLogger(__name__)

__all__ = ["MAX_PLACES", "find_number_places", "google_guesses"]

GOOGLE_AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
# Towns, cities and city parts (boroughs, London's postal towns). Google
# takes at most five types.
_PLACE_TYPES = ["locality", "sublocality", "postal_town", "administrative_area_level_3"]
# Google answers while the person types: a slow answer is worth less than none.
_GOOGLE_TIMEOUT = httpx.Timeout(3.0)

MAX_PLACES = 5
# The same city's stock is asked once per 10 minutes, not on every keystroke.
STOCK_TTL_SECONDS = 600.0
# Each keystroke can add one entry (the text as typed): cap the memory used.
_STOCK_CACHE_MAX = 4096
# (country, number type, capabilities, city, region) -> (expires at, in stock)
_StockKey = tuple[str, str, tuple[str, ...], str, str | None]
_stock_cache: dict[_StockKey, tuple[float, bool]] = {}
_warned_no_key = False


def _now() -> float:
    return time.monotonic()


def _parse_suggestions(data: object, country: str) -> list[NumberPlace]:
    """Places from a Places Autocomplete (New) answer. A suggestion with a
    missing or odd field is skipped; the others are kept."""
    suggestions = data.get("suggestions") if isinstance(data, dict) else None
    regions = REGIONS.get(country, {})
    places: list[NumberPlace] = []
    for suggestion in suggestions if isinstance(suggestions, list) else []:
        try:
            prediction = suggestion["placePrediction"]
            parts = prediction["structuredFormat"]
            name = parts["mainText"]["text"].strip()
            secondary = (parts.get("secondaryText") or {}).get("text") or ""
            label = ((prediction.get("text") or {}).get("text") or name).strip()
        except (KeyError, TypeError, AttributeError):
            continue
        # The quote request takes a city of 1 to 64 characters.
        if not name or len(name) > 64:
            continue
        # US and Canada only: "NY, USA" or "Brooklyn, NY, USA" names the
        # state that tells same-named cities apart. Elsewhere region is None:
        # the quote request takes a region for US and CA only.
        region = next(
            (
                part.strip().upper()
                for part in secondary.split(",")
                if part.strip().upper() in regions
            ),
            None,
        )
        places.append(NumberPlace(city=name, region=region, label=label or name))
    return places


async def google_guesses(
    query: str, country: str, *, client: httpx.AsyncClient | None = None
) -> list[NumberPlace]:
    """Google's best places in ``country`` for ``query``, best first. Never
    raises: no key, an HTTP error, a timeout or a bad answer logs a warning
    and gives no guesses."""
    global _warned_no_key
    key = settings.google_api_key
    if not key:
        # Once per process: this runs on every keystroke.
        if not _warned_no_key:
            _warned_no_key = True
            logger.warning(
                "number place search: GOOGLE_API_KEY is not set; "
                "searching exact city names only"
            )
        return []
    body = {
        "input": query,
        # CLDR region codes, as the Places API (New) reference says.
        "includedRegionCodes": [country.lower()],
        "includedPrimaryTypes": _PLACE_TYPES,
        "languageCode": "en",
    }
    headers = {"X-Goog-Api-Key": key}
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=_GOOGLE_TIMEOUT) as own:
                resp = await own.post(
                    GOOGLE_AUTOCOMPLETE_URL, json=body, headers=headers
                )
        else:
            resp = await client.post(
                GOOGLE_AUTOCOMPLETE_URL,
                json=body,
                headers=headers,
                timeout=_GOOGLE_TIMEOUT,
            )
        resp.raise_for_status()
        return _parse_suggestions(resp.json(), country)
    except Exception as exc:
        # The status only: Google's error text can echo the request.
        status = (
            exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError)
            else type(exc).__name__
        )
        logger.warning("number place search: Google autocomplete failed (%s)", status)
        return []


def _candidates(guesses: list[NumberPlace], query: str) -> list[NumberPlace]:
    """Google's guesses, then the text as typed as an exact city name (unless
    a guess has that name), without repeats."""
    places = list(guesses)
    if not any(g.city.lower() == query.lower() for g in guesses):
        places.append(NumberPlace(city=query, region=None, label=query))
    seen: set[tuple[str, str | None]] = set()
    unique: list[NumberPlace] = []
    for place in places:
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
    kind: NumberType,
    capabilities: list[str],
    providers: list[str],
    place: NumberPlace,
) -> bool:
    """True when some carrier has a number in this place. A carrier failure
    counts as no stock and is not remembered, so the next search asks again."""
    key: _StockKey = (
        country,
        kind,
        tuple(sorted(capabilities)),
        place.city.lower(),
        place.region,
    )
    now = _now()
    hit = _stock_cache.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    try:
        offers, unavailable = await discover_offers(
            org,
            country,
            kind,
            capabilities,
            providers=providers,
            city=place.city,
            region=place.region,
            count=1,
        )
    except Exception:
        logger.warning(
            "number place search: stock check failed: country=%s type=%s",
            country,
            kind,
            exc_info=True,
        )
        return False
    in_stock = bool(offers)
    if in_stock or not unavailable:
        _remember(key, in_stock, now)
    return in_stock


async def find_number_places(
    org: UUID,
    country: str,
    query: str,
    number_type: NumberType = "local",
    capabilities: list[str] | None = None,
) -> list[NumberPlace]:
    """Up to ``MAX_PLACES`` places in ``country`` that match ``query`` and
    have a ``number_type`` number with ``capabilities`` in stock, in Google's
    order. ``country`` is an upper-case code the caller checked."""
    capabilities = capabilities or ["voice"]
    # The same carriers POST /numbers/quotes asks: those whose own catalog
    # lists this kind, so a place shown here has offers there too.
    providers = [
        p
        for p in PROVIDERS
        if telephony_catalog.capabilities(country, number_type, p) is not None
    ]
    if not providers:
        return []
    candidates = _candidates(await google_guesses(query, country), query)
    stocked = await asyncio.gather(
        *(
            _in_stock(org, country, number_type, capabilities, providers, place)
            for place in candidates
        )
    )
    return [p for p, ok in zip(candidates, stocked) if ok][:MAX_PLACES]
