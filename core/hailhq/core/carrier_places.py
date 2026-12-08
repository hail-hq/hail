"""The names carriers use for a US or Canadian city, when they differ from
the city's own name.

Carriers file local numbers under their own place names, often the phone
system's rate center names: "NEW YORK CITY" or "New York City Zone" for New
York, "OTTAWA-HULL" for Ottawa. A search by the city's name finds nothing
at a carrier that spells it another way, even when it has many numbers
there. Telnyx lists its place names for each state or province, with how
many numbers each has; that list is kept a day per state, and the names
that start with the city's name are searched when the city's own name finds
nothing.

Not essential: when the list cannot be read, searches use the city's name
only, as before.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata

from hailhq.core.config import settings
from hailhq.core.providers.telnyx import TelnyxClient, get_http_client
from hailhq.core.regions import REGIONS

logger = logging.getLogger(__name__)

__all__ = ["other_names", "plain"]

# A state's place names change slowly: read once a day.
NAMES_TTL_SECONDS = 86400.0
# After a failed read, try again after this long.
_FAILED_TTL_SECONDS = 300.0
# The most other names searched for one city, most numbers first.
MAX_NAMES = 2
# A search waits at most this long for a state's names (about 1 to 3
# seconds to read); the read goes on for the next search.
_WAIT_SECONDS = 4.0
_PAGE_SIZE = 250
# Words carriers add to a city's name for the same place: "NEW YORK CITY",
# "New York City Zone". A name with only these after the city's name comes
# first.
_SAME_PLACE_WORDS = frozenset({"city", "zone", "zn", "metro", "metropolitan"})

# (country, state) -> (kept until, {place name: numbers})
_names: dict[tuple[str, str], tuple[float, dict[str, int]]] = {}
_reading: dict[tuple[str, str], asyncio.Task[dict[str, int]]] = {}
# Letters NFKD does not split into a base letter and an accent.
_LETTERS = str.maketrans(
    {
        "ł": "l",
        "ø": "o",
        "æ": "ae",
        "œ": "oe",
        "ß": "ss",
        "đ": "d",
        "ð": "d",
        "þ": "th",
        "ħ": "h",
        "ı": "i",
    }
)


def plain(text: str) -> str:
    """Text for matching: no accents, no case, punctuation read as a space
    ("OTTAWA-HULL" reads "ottawa hull", "St. Louis" reads "st louis")."""
    folded = unicodedata.normalize("NFKD", text.casefold().translate(_LETTERS))
    letters = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join("".join(c if c.isalnum() else " " for c in letters).split())


def _rank(city: str, name: str) -> tuple[int, int] | None:
    """How well a carrier's place name stands for ``city``: None when it
    does not start with the city's name, or is that name exactly (already
    searched). Names that only add same-place words ("CITY", "ZONE",
    numbers) come first."""
    want, have = plain(city).split(), plain(name).split()
    if not want or have[: len(want)] != want or len(have) == len(want):
        return None
    extra = have[len(want) :]
    same = all(w in _SAME_PLACE_WORDS or w.isdigit() for w in extra)
    return (0 if same else 1, len(extra))


async def other_names(country: str, region: str | None, city: str) -> list[str]:
    """Other names carriers use for ``city`` in ``region`` (a US state or
    Canadian province code), as the carrier writes them, most numbers
    first; at most ``MAX_NAMES``. Empty when none is known or the names
    cannot be read. Never raises."""
    if not region or country not in REGIONS or not settings.telnyx_api_key:
        return []
    names = await _state_names(country, region)
    ranked = sorted(
        (rank, -count, name)
        for name, count in names.items()
        if (rank := _rank(city, name)) is not None
    )
    # A name that only adds same-place words ("NEW YORK CITY") is the city.
    # Without one, a name that adds more ("OTTAWA-HULL" for Ottawa) is the
    # carrier's nearest; with one, such a name is another town ("NEW YORK
    # MILLS").
    if ranked and ranked[0][0][0] == 0:
        ranked = [r for r in ranked if r[0][0] == 0]
    return [name for _, _, name in ranked[:MAX_NAMES]]


async def _state_names(country: str, region: str) -> dict[str, int]:
    key = (country, region)
    hit = _names.get(key)
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]
    task = _reading.get(key)
    if task is None or task.done():
        task = asyncio.ensure_future(_read(country, region))
        _reading[key] = task
    done, _ = await asyncio.wait([task], timeout=_WAIT_SECONDS)
    if not done:
        # Still reading: this search goes on with the city's name only.
        return {}
    return task.result()


async def _read(country: str, region: str) -> dict[str, int]:
    """Telnyx's place names in a state with their numbers, kept a day; empty
    (kept a few minutes) when Telnyx does not answer."""
    key = (country, region)
    names: dict[str, int] = {}
    try:
        client = TelnyxClient(client=get_http_client())
        page = 1
        while True:
            body = await client.request(
                "GET",
                "/inventory_coverage",
                params={
                    "filter[country_code]": country,
                    "filter[administrative_area]": region,
                    "filter[groupBy]": "locality",
                    "filter[phone_number_type]": "local",
                    "filter[count]": "true",
                    "page[size]": str(_PAGE_SIZE),
                    "page[number]": str(page),
                },
                retry_rate_limit=True,
            )
            for row in body.get("data") or []:
                name = row.get("group")
                if isinstance(name, str) and name:
                    names[name] = names.get(name, 0) + int(row.get("count") or 0)
            pages = (body.get("meta") or {}).get("total_pages") or 1
            if page >= pages:
                break
            page += 1
    except Exception:
        logger.warning(
            "carrier place names not read: country=%s region=%s",
            country,
            region,
            exc_info=True,
        )
        _names[key] = (time.monotonic() + _FAILED_TTL_SECONDS, {})
        return {}
    _names[key] = (time.monotonic() + NAMES_TTL_SECONDS, names)
    return names
