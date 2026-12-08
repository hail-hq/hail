"""The names carriers use for a US or Canadian city, when they differ from
the city's own name.

Carriers file local numbers under their own place names, often the phone
system's rate center names: "NEW YORK CITY" or "New York City Zone" for New
York, "OTTAWA-HULL" for Ottawa. A search by the city's name finds nothing
at a carrier that spells it another way, even when it has many numbers
there. Telnyx lists its place names for each state or province, with how
many numbers each has (``providers.voice.telnyx.place_names``); that list
is kept a day per state. A name stands for the city when it is the city's
name with only same-place words after it ("CITY", "ZONE", numbers), or the
city's name joined to another by a hyphen (a rate center named for two
places). A name with other words after the city's ("YORK HAVEN" for York)
is another town. When the list has the city's own name, the carrier files
the city under it and no other name is used ("UNION CITY" is not Union).
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata

from hailhq.core.config import settings
from hailhq.core.providers.voice import telnyx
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
_WAIT_SECONDS = 5.0
# Words carriers add to a city's name for the same place: "NEW YORK CITY",
# "New York City Zone".
_SAME_PLACE_WORDS = frozenset({"city", "zone", "zn", "metro", "metropolitan"})

# (country, state) -> (kept until, {place name: numbers}, or None after a
# failed read)
_names: dict[tuple[str, str], tuple[float, dict[str, int] | None]] = {}
# Reads in progress; a task belongs to the event loop that started it.
_reading: dict[tuple[str, str], asyncio.Task[dict[str, int] | None]] = {}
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


def _stands_for(city: str, name: str) -> bool:
    """Whether a carrier's place name stands for ``city``, other than the
    city's own name (see the module docstring)."""
    want = plain(city).split()
    have = plain(name).split()
    if not want or have[: len(want)] != want or len(have) == len(want):
        return False
    if all(w in _SAME_PLACE_WORDS or w.isdigit() for w in have[len(want) :]):
        return True
    # "OTTAWA-HULL": a rate center named for the city and one other place.
    # "HASTINGS-ON-HUDSON" is one town's name, not two places.
    return name.count("-") == 1 and plain(name.split("-")[0]) == plain(city)


async def other_names(country: str, region: str | None, city: str) -> list[str] | None:
    """Other names carriers use for ``city`` in ``region`` (a US state or
    Canadian province code), as the carrier writes them, most numbers
    first; at most ``MAX_NAMES``. Empty when there are none. None when the
    names could not be read (yet): an empty search is then not known to be
    final. Never raises."""
    if not region or country not in REGIONS or not settings.telnyx_api_key:
        return []
    names = await _state_names(country, region)
    if names is None:
        return None
    want = plain(city)
    if any(plain(name) == want and count > 0 for name, count in names.items()):
        return []
    found = sorted(
        (-count, name) for name, count in names.items() if _stands_for(city, name)
    )
    return [name for _, name in found[:MAX_NAMES]]


async def _state_names(country: str, region: str) -> dict[str, int] | None:
    key = (country, region)
    hit = _names.get(key)
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]
    loop = asyncio.get_running_loop()
    task = _reading.get(key)
    if task is not None and not task.done() and task.get_loop() is not loop:
        # A read left by an earlier event loop: stop it, read again here.
        try:
            task.cancel()
        except RuntimeError:
            pass  # Its loop is closed: nothing left to stop.
        task = None
    if task is None or task.done():
        task = loop.create_task(_read(country, region))
        _reading[key] = task
    done, _ = await asyncio.wait([task], timeout=_WAIT_SECONDS)
    if not done or task.cancelled():
        # Still reading: this search does not know the names yet.
        return None
    return task.result()


async def _read(country: str, region: str) -> dict[str, int] | None:
    """Telnyx's place names in a state, kept a day; None (kept a few
    minutes) when Telnyx does not answer."""
    key = (country, region)
    try:
        names = await telnyx.place_names(country, region)
    except Exception:
        logger.warning(
            "carrier place names not read: country=%s region=%s",
            country,
            region,
            exc_info=True,
        )
        _names[key] = (time.monotonic() + _FAILED_TTL_SECONDS, None)
        return None
    _names[key] = (time.monotonic() + NAMES_TTL_SECONDS, names)
    return names
