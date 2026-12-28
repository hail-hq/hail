"""Google Places Autocomplete (New): place names from what a person typed.

The number place search (``hailhq.core.number_places``) reads nicknames
("NYC") and city parts ("Brooklyn") through it. It signs in as Hail's Google
Cloud service account (``hailhq.core.google_cloud``), with Places API (New)
turned on in that project. It never raises. An HTTP error (a quota 429 too), a timeout or a bad answer
logs a warning and gives None, so a caller can tell "Google failed" from
"no match". No Google Cloud project gives an empty list: the search then checks exact city
names only, which is not a failure.

A city part (a ``sublocality``, such as Brooklyn) gets its parent city
(the first part of ``secondaryText``, "New York") as ``city``, and keeps
its own name in ``label``. Carriers list such numbers under the parent
city: a live quote for local numbers in "Brooklyn, NY" finds none, while
"New York, NY" finds numbers, 718 numbers among them. Google does not
always name the parent: for Brooklyn, Queens and the Bronx ``secondaryText``
is just "NY, USA". Such a city part keeps its own name as ``city`` and is
marked ``needs_city``.

Names come in English (``languageCode: "en"``): carriers list cities by
their English names (a live quote finds Munich and Milan numbers at every
carrier that has them, while München and Milano find only some).

Google can answer a nickname with the nickname itself as the place name
("NYC, NY, USA" for "nyc"), which carriers do not list. ``google_city``
gives the city such a place, or a city part with no named parent, is in:
Place Details (New) names it ("New York" for NYC); a city part with no
city in its details gets the nearest town or city whose area holds it, in
the same state or region when Google names one (Nearby Search (New): New
York for Brooklyn, not Mount Vernon, which is nearer to the Bronx). The search asks it for one
such place per search, only when that place has no stock.

No ``sessionToken`` is sent. Most searches never reach Place Details, and
a session that does not is billed per request anyway. A session token
would also tie an autocomplete answer to one search, while the search
keeps answers 10 minutes for everyone who types the same text.

``google_address`` finds a whole street address, for one a carrier does not
know as written (``hailhq.core.providers.verification``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import NamedTuple

import httpx
import logfire
from google.auth.exceptions import DefaultCredentialsError
from hailhq.core import google_cloud
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NumberPlace

logger = logging.getLogger(__name__)

__all__ = [
    "AUTOCOMPLETE_URL",
    "DETAILS_URL",
    "NEARBY_URL",
    "GoogleCity",
    "GooglePlace",
    "google_address",
    "google_city",
    "google_guesses",
]

AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
DETAILS_URL = "https://places.googleapis.com/v1/places/"
NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
# The nearest town or city to a city part is looked for this far away.
_NEARBY_METERS = 30000.0
# Place Details parts that name a city, best first.
_CITY_TYPES = ("locality", "postal_town", "administrative_area_level_3")
# Towns, cities and city parts (boroughs, London's postal towns). Google
# takes at most five types.
_PLACE_TYPES = ["locality", "sublocality", "postal_town", "administrative_area_level_3"]
# Google answers while the person types: a slow answer is worth less than
# none. httpx's timeout is per step (connect, send, each read), so the whole
# call also has one deadline.
_TIMEOUT = httpx.Timeout(3.0)
_TOTAL_SECONDS = 3.0
_warned_no_project = False
_warned_no_credentials = False


class GooglePlace(NamedTuple):
    place: NumberPlace
    # Google's id for the place, for google_city. None when Google gave none.
    place_id: str | None
    # A city part whose parent city Google did not name: its own name may
    # not be a city carriers list.
    needs_city: bool = False


def _parse_suggestions(data: object, country: str) -> list[GooglePlace]:
    """Places from an autocomplete answer. Google leaves ``suggestions`` out
    when nothing matches: that is an empty list. An answer of another shape
    raises TypeError. A suggestion with a missing or odd field is skipped;
    the others are kept."""
    if not isinstance(data, dict):
        raise TypeError("autocomplete answer is not an object")
    suggestions = data.get("suggestions", [])
    if not isinstance(suggestions, list):
        raise TypeError("autocomplete suggestions is not a list")
    regions = REGIONS.get(country, {})
    places: list[GooglePlace] = []
    for suggestion in suggestions:
        try:
            prediction = suggestion["placePrediction"]
            parts = prediction["structuredFormat"]
            name = parts["mainText"]["text"].strip()
            secondary = (parts.get("secondaryText") or {}).get("text") or ""
            label = ((prediction.get("text") or {}).get("text") or name).strip()
            types = prediction.get("types") or []
            city_part = any(str(t).startswith("sublocality") for t in types)
            place_id = prediction.get("placeId")
            place_id = place_id if isinstance(place_id, str) and place_id else None
        except (KeyError, TypeError, AttributeError):
            continue
        label = label or name
        parent = _parent_city(secondary, regions) if city_part else None
        if parent:
            name = parent
        # The quote request takes a city of 1 to 64 characters.
        if not name or len(name) > 64:
            continue
        # US and Canada only: "NY, USA" or "New York, NY, USA" (a borough)
        # names the state that tells same-named cities apart: the first part
        # that is a state code. Elsewhere region is None: the quote request
        # takes a region for US and CA only.
        region = next(
            (
                part.strip().upper()
                for part in secondary.split(",")
                if part.strip().upper() in regions
            ),
            None,
        )
        places.append(
            GooglePlace(
                NumberPlace(city=name, region=region, label=label),
                place_id,
                needs_city=city_part and not parent,
            )
        )
    return places


def _parent_city(secondary: str, regions: dict[str, str]) -> str | None:
    """The city a city part belongs to: the first part of ``secondaryText``
    ("New York" in "New York, NY, USA"), when it is a name and not just a
    state code or the country ("NY, USA", "USA")."""
    parts = [p.strip() for p in secondary.split(",")]
    if len(parts) < 2 or not parts[0] or len(parts[0]) > 64:
        return None
    if parts[0].upper() in regions:
        return None
    return parts[0]


async def _auth(url: str) -> dict[str, str] | None:
    """Signed headers, or None when Hail's Google Cloud credentials cannot
    load (a missing or bad key file): Google is then off, like with no
    project, and one warning says so. A slow token refresh still raises,
    so the caller counts it as a failure and tries again later."""
    global _warned_no_credentials
    try:
        return await google_cloud.auth_headers(url)
    except google_cloud.GoogleCloudUnavailable as exc:
        # Only a key file that cannot load turns Google off. A slow or failed
        # token refresh (RefreshError, TransportError) is a failure to retry.
        cause = exc.__cause__
        if isinstance(cause, TimeoutError) or not isinstance(
            cause, (DefaultCredentialsError, OSError)
        ):
            raise
        if not _warned_no_credentials:
            _warned_no_credentials = True
            logger.warning(
                "number place search: Google Cloud credentials cannot load "
                "(GOOGLE_APPLICATION_CREDENTIALS); searching exact city names only"
            )
        return None


async def google_guesses(
    query: str, country: str, *, client: httpx.AsyncClient | None = None
) -> list[GooglePlace] | None:
    """Google's best places in ``country`` for ``query``, best first (an
    empty list when nothing matches, or when no Google Cloud project is
    set). Never raises: a failure logs a warning and gives None."""
    global _warned_no_project
    if not google_cloud.configured():
        # Once per process: this runs while people type.
        if not _warned_no_project:
            _warned_no_project = True
            logger.warning(
                "number place search: GOOGLE_CLOUD_PROJECT is not set; "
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
    try:
        async with asyncio.timeout(_TOTAL_SECONDS):
            headers = await _auth(AUTOCOMPLETE_URL)
            if headers is None:
                return []
            if client is None:
                async with httpx.AsyncClient(timeout=_TIMEOUT) as own:
                    resp = await own.post(AUTOCOMPLETE_URL, json=body, headers=headers)
            else:
                resp = await client.post(
                    AUTOCOMPLETE_URL, json=body, headers=headers, timeout=_TIMEOUT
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
        return None


def _city_in(parts: object) -> str | None:
    """The town or city named in Place ``addressComponents``, if any."""
    if not isinstance(parts, list):
        return None
    for wanted in _CITY_TYPES:
        for part in parts:
            if not isinstance(part, dict):
                continue
            name = str(part.get("longText") or "").strip()
            if wanted in (part.get("types") or []) and 0 < len(name) <= 64:
                return name
    return None


def _state_in(parts: object) -> str | None:
    """The state or region named in Place ``addressComponents``, if any."""
    if not isinstance(parts, list):
        return None
    for part in parts:
        if isinstance(part, dict) and "administrative_area_level_1" in (
            part.get("types") or []
        ):
            return str(part.get("longText") or "") or None
    return None


class GoogleCity(NamedTuple):
    # The town or city, or None when Google names none.
    city: str | None
    # True when Google failed or did not answer in time: try again later.
    failed: bool


def _contains(viewport: object, location: dict) -> bool:
    """Whether a Place ``viewport`` holds ``location`` (both from Google)."""
    try:
        low, high = viewport["low"], viewport["high"]  # type: ignore[index]
        lat, lng = location["latitude"], location["longitude"]
        west, east = low["longitude"], high["longitude"]
        # An area across the 180th meridian has its west edge east of its
        # east edge.
        in_lng = west <= lng <= east if west <= east else lng >= west or lng <= east
        return low["latitude"] <= lat <= high["latitude"] and in_lng
    except (KeyError, TypeError):
        return False


async def google_city(
    place_id: str, *, client: httpx.AsyncClient | None = None
) -> GoogleCity:
    """The town or city Google puts ``place_id`` in, in English ("New York"
    for the place Google named "NYC", and for Brooklyn). Never raises: a
    failure logs a warning and says ``failed``; no Google Cloud project gives
    no city."""
    if not google_cloud.configured():
        return GoogleCity(None, False)
    try:
        async with asyncio.timeout(_TOTAL_SECONDS):
            auth = await _auth(DETAILS_URL)
            if auth is None:
                return GoogleCity(None, False)
            if client is None:
                async with httpx.AsyncClient(timeout=_TIMEOUT) as own:
                    return GoogleCity(await _city(own, auth, place_id), False)
            return GoogleCity(await _city(client, auth, place_id), False)
    except Exception as exc:
        status = (
            exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError)
            else type(exc).__name__
        )
        logger.warning("number place search: Google place details failed (%s)", status)
        # 400 or 403: the account or the request is refused, and asking again
        # will not help. Not a failure to retry: no city.
        return GoogleCity(None, status not in (400, 403))


async def _city(
    client: httpx.AsyncClient, auth: dict[str, str], place_id: str
) -> str | None:
    """Place Details first; for a place with no town or city in it, the
    nearest town or city whose area holds it, in the same state or region
    (Nearby Search). The nearest one alone can be a small town next door:
    the Bronx is nearer to Mount Vernon than to New York's center."""
    resp = await client.get(
        DETAILS_URL + place_id,
        headers={
            **auth,
            "X-Goog-FieldMask": "addressComponents,location",
        },
        params={"languageCode": "en"},
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    details = resp.json()
    parts = details.get("addressComponents")
    city = _city_in(parts)
    location = details.get("location")
    state = _state_in(parts)
    if city is not None or not isinstance(location, dict):
        return city
    resp = await client.post(
        NEARBY_URL,
        json={
            "includedPrimaryTypes": ["locality"],
            "rankPreference": "DISTANCE",
            # The most Google gives: small towns near a city part can be
            # nearer than the city that holds it.
            "maxResultCount": 20,
            "languageCode": "en",
            "locationRestriction": {
                "circle": {"center": location, "radius": _NEARBY_METERS}
            },
        },
        headers={
            **auth,
            "X-Goog-FieldMask": "places.addressComponents,places.viewport",
        },
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    for near in resp.json().get("places") or []:
        if not isinstance(near, dict):
            continue
        near_parts = near.get("addressComponents")
        same_state = state is None or _state_in(near_parts) == state
        if same_state and _contains(near.get("viewport"), location):
            found = _city_in(near_parts)
            if found:
                return found
    return None


async def google_address(
    street: str,
    city: str,
    postal_code: str,
    country: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str] | None:
    """The address Google finds for a typed one: ``street``, ``city``,
    ``region`` and ``postal_code``. The city can have its English name. It can
    be another address: check it before use. None for no match, no Google Cloud
    project or a failure. Never raises, and never logs the address."""
    if not google_cloud.configured():
        return None
    try:
        async with asyncio.timeout(_TOTAL_SECONDS):
            auth = await _auth(AUTOCOMPLETE_URL)
            if auth is None:
                return None
            query = f"{street}, {postal_code} {city}"
            if client is None:
                async with httpx.AsyncClient(timeout=_TIMEOUT) as own:
                    return await _address(own, auth, query, country)
            return await _address(client, auth, query, country)
    except Exception as exc:
        status = (
            exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError)
            else type(exc).__name__
        )
        logger.warning("address lookup: Google failed (%s)", status)
        return None


async def _address(
    client: httpx.AsyncClient, auth: dict[str, str], query: str, country: str
) -> dict[str, str] | None:
    resp = await client.post(
        AUTOCOMPLETE_URL,
        json={"input": query, "includedRegionCodes": [country.lower()]},
        headers=auth,
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    ids = [
        p["placeId"]
        for s in resp.json().get("suggestions") or []
        if (p := s.get("placePrediction")) and p.get("placeId")
    ]
    if not ids:
        return None
    # Not traced: the place id in the URL stands for the person's address.
    with logfire.suppress_instrumentation():
        resp = await client.get(
            DETAILS_URL + ids[0],
            headers={**auth, "X-Goog-FieldMask": "postalAddress"},
            timeout=_TIMEOUT,
        )
    resp.raise_for_status()
    found = resp.json().get("postalAddress") or {}
    lines = found.get("addressLines") or []
    if not lines or not found.get("postalCode"):
        return None
    return {
        "street": str(lines[0]).strip(),
        "city": str(found.get("locality") or "").strip(),
        "region": str(found.get("administrativeArea") or "").strip(),
        "postal_code": str(found["postalCode"]).strip(),
    }
