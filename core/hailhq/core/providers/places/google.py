"""Google Places Autocomplete (New): place names from what a person typed.

The number place search (``hailhq.core.number_places``) reads nicknames
("NYC") and city parts ("Brooklyn") through it. It uses ``GOOGLE_API_KEY``
with Places API (New) turned on in that key's Google Cloud project. It
never raises: no key, an HTTP error, a timeout or a bad answer logs a
warning and gives None, so a caller can tell "Google failed" from "no
match" and keep only real answers.

Names come in English (``languageCode: "en"``): carriers list cities by
their English names (a live quote finds Munich and Milan numbers at every
carrier that has them, while München and Milano find only some).

No ``sessionToken`` is sent. A session that never reaches Place Details is
billed per request anyway, so a token would save nothing here.
"""

from __future__ import annotations

import logging

import httpx
from hailhq.core.config import settings
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NumberPlace

logger = logging.getLogger(__name__)

__all__ = ["AUTOCOMPLETE_URL", "google_guesses"]

AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
# Towns, cities and city parts (boroughs, London's postal towns). Google
# takes at most five types.
_PLACE_TYPES = ["locality", "sublocality", "postal_town", "administrative_area_level_3"]
# Google answers while the person types: a slow answer is worth less than none.
_TIMEOUT = httpx.Timeout(3.0)
_warned_no_key = False


def _parse_suggestions(data: object, country: str) -> list[NumberPlace]:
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
    places: list[NumberPlace] = []
    for suggestion in suggestions:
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
        places.append(NumberPlace(city=name, region=region, label=label or name))
    return places


async def google_guesses(
    query: str, country: str, *, client: httpx.AsyncClient | None = None
) -> list[NumberPlace] | None:
    """Google's best places in ``country`` for ``query``, best first (an
    empty list when nothing matches). Never raises: any failure, or no key,
    logs a warning and gives None."""
    global _warned_no_key
    key = settings.google_api_key
    if not key:
        # Once per process: this runs while people type.
        if not _warned_no_key:
            _warned_no_key = True
            logger.warning(
                "number place search: GOOGLE_API_KEY is not set; "
                "searching exact city names only"
            )
        return None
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
