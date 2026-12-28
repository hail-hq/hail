"""Places with local numbers in stock, from what a person typed.

Carriers search by the exact city name they list ("New York"), so a
nickname ("NYC") or a borough finds nothing. Google Places Autocomplete
(``hailhq.core.providers.places.google``) turns what was typed into real
place names; a live carrier check then keeps only the places where Hail has
a local number in stock. ``GET /numbers/places`` serves it, and a client
sends a place's ``city`` and ``region`` to ``POST /numbers/quotes``.

The check asks each carrier's inventory search only, not its prices or
paperwork rules, so it stays fast. A place is shown when a carrier has
numbers there; the quote can still drop a number for its price or
paperwork rules.

Only local numbers belong to a city, so the search is for local numbers.
It asks for voice and SMS unless told otherwise, the same default as the
quote tools, so a place shown here is searched for the same numbers there.

Google can name a nickname's place by the nickname itself ("NYC, NY, USA"
for "nyc"), or give a city part with no city (Brooklyn: "NY, USA"). For
the first such place, the town or city Google puts it in ("New York") is
asked for as soon as Google answers, and checked in the same region at
once, next to the other checks. It takes that place's slot in the list only
when that place has no stock. When a later such place is the first with no
stock (rare), its city is asked for after the other checks instead. One
place per search is replaced this way. When Google names another city for
a place that repeats what was typed, the places Google gave after it are
loose guesses ("Kingdom" for "nyc"): those that hold neither the typed text
nor the real city's name are dropped before any carrier is asked.

When none of Google's places has stock (or Google gives none: no key,
Places API (New) off, a failure, no match), the text as typed is checked
as an exact city name too, as ``POST /numbers/quotes`` does: a carrier can
list a city under another spelling ("Saint Louis" for "St. Louis"). In the
US and Canada a place found that way gets its state or province from the
offers, one place per state ("Austin, TX" and "Austin, MN"); with no known
state in its offers it stays as it is, with no region (a quote takes a city
alone).

The stock checks take seconds. ``stock=False`` skips them and answers with
Google's places alone, in about the time Google takes: a person who has
finished typing a city's own name can have it quoted at once, and the quote
says whether it has numbers.

The answer is ``incomplete`` when Google failed, a place could not be
checked in time, or a carrier failed where it could change the answer: a
place with no stock, or a US or Canada place with no region whose regions
it might add. No key is not a failure.

Load stays bounded while people type: Google answers and stock answers are
kept for 10 minutes, and at most 16 stock checks ask the carriers at once
per process. A search waits at most 8 seconds for its checks after Google
answers, 3 for the real city's check from when it starts, and 3 more for
the text as typed. A check still asking a carrier then keeps its slot until it ends
(its answer is cached for the next search); one still waiting for a slot
is dropped.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from collections import OrderedDict
from typing import Generic, NamedTuple, TypeVar
from uuid import UUID

from hailhq.core import telephony_catalog
from hailhq.core.carrier_offer import SEARCH_OFFERS_PER_CARRIER
from hailhq.core.number_offers import PROVIDERS, discover_stock
from hailhq.core.providers.places.google import GooglePlace, google_city, google_guesses
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NumberPlace

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_CAPABILITIES", "MAX_PLACES", "PlaceSearch", "find_number_places"]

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
# makes at once (MAX_PLACES Google places plus one real city; the text as
# typed comes after), so one search never waits on itself.
_CARRIER_CHECKS = 16
# A search waits this many seconds for all its stock checks, counted from
# Google's answer, waiting for a slot included. A place not checked by then
# is left out, and the answer is incomplete, so requests do not queue.
_CHECK_DEADLINE_SECONDS = 8.0
# The text as typed is checked after the first round, in its own few
# seconds, so a slow first round does not leave it no time. A real city's
# check runs next to the first round, with as long as that round; the
# search waits for it at most this long after the later of the round's end
# and Google's answer (Google has its own time limit).
_TYPED_DEADLINE_SECONDS = 3.0
# How long a search waits for Google to name the real city of a place that
# repeats what was typed, before its stock checks start.
_NAME_WAIT_SECONDS = 1.0
# What a number must support when the caller does not say: voice and SMS,
# as quote_numbers and the CLI's quotes ask by default.
DEFAULT_CAPABILITIES = ("voice", "sms")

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


# (country, capabilities, city as sent to the carriers, region) -> the
# regions of the numbers found (None for a number with no region); empty
# when nothing is in stock.
_stock_cache: _TtlCache[
    tuple[str, tuple[str, ...], str, str | None], frozenset[str | None]
] = _TtlCache(_CACHE_MAX, CACHE_TTL_SECONDS)
# (country, typed text in lower case with single spaces) -> Google's places
_google_cache: _TtlCache[tuple[str, str], list[GooglePlace]] = _TtlCache(
    _CACHE_MAX, CACHE_TTL_SECONDS
)
# Google place id -> its real city name
_city_cache: _TtlCache[str, str] = _TtlCache(_CACHE_MAX, CACHE_TTL_SECONDS)
# Google place ids Google named no city for. Kept 1 minute only: a short
# answer from Google (a field left out) must not hide a city for long.
NO_CITY_TTL_SECONDS = 60.0
_no_city_cache: _TtlCache[str, None] = _TtlCache(_CACHE_MAX, NO_CITY_TTL_SECONDS)
_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None
# Checks a search stopped waiting for while they still asked a carrier: kept
# here so they run to the end and give their slot back.
_unwaited: set[asyncio.Task[_Stock]] = set()


class PlaceSearch(NamedTuple):
    places: list[NumberPlace]
    # True when Google failed, a place could not be checked in time, or a
    # carrier failed where it could change the answer (see the module
    # docstring): the list may be short. Try again.
    incomplete: bool


class _Stock(NamedTuple):
    # Regions of the numbers found (None for a number with no region).
    regions: frozenset[str | None]
    incomplete: bool

    @property
    def found(self) -> bool:
        return bool(self.regions)


_UNCHECKED = _Stock(frozenset(), True)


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


def _plain(text: str) -> str:
    """Text for matching: no accents, no case, and punctuation read as a
    space ("Winston-Salem" and "St. Louis" read "winston salem", "st
    louis"; "Łódź" reads "lodz")."""
    folded = unicodedata.normalize("NFKD", text.casefold().translate(_LETTERS))
    letters = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join("".join(c if c.isalnum() else " " for c in letters).split())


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


def _matches(place: NumberPlace, text: str) -> bool:
    """Whether the place's own name holds ``text`` at the start of a word:
    "new y" and "york" match New York, "brooklyn" matches the borough
    labeled "Brooklyn, New York, NY, USA"; "nyc" does not match Kingdom.
    The label's first part only: its region and country are not names."""
    typed = _plain(text)
    names = (place.city, place.label.split(",")[0])
    return bool(typed) and any(f" {_plain(n)}".find(f" {typed}") >= 0 for n in names)


def _read_result(task: asyncio.Task) -> None:
    """Reads a finished task's error, so asyncio does not log it as never
    retrieved; it is logged here instead."""
    if not task.cancelled() and task.exception() is not None:
        logger.warning(
            "number place search: real city lookup failed",
            exc_info=task.exception(),
        )


def _known_in_stock(country: str, capabilities: list[str], place: NumberPlace) -> bool:
    """Whether a stock answer kept from the last 10 minutes found numbers in
    ``place``."""
    hit = _stock_cache.get(_stock_key(country, capabilities, place), _now())
    return bool(hit and hit[0])


def _closest(
    places: list[GooglePlace], query: str, real_city: str | None
) -> list[GooglePlace]:
    """Google's places, without its loose guesses after a nickname. When
    Google's first place only repeats what was typed ("NYC") and Google
    names another city for it (``real_city``, "New York"), the places after
    it that hold neither the typed text nor that city's name are loose
    guesses ("Kingdom", "Fire Island" for "nyc"): they are dropped before
    any carrier is asked. The echo stays, and its real city is checked in
    its place. A real town typed by its name ("Mt Pleasant"), or no city
    named, keeps every place."""
    if real_city is None or not places:
        return places
    return [
        places[0],
        *(
            g
            for g in places[1:]
            if _matches(g.place, query) or _matches(g.place, real_city)
        ),
    ]


async def _guesses(query: str, country: str) -> tuple[list[GooglePlace], bool]:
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


def _typed_name(text: str) -> str:
    """A typed city as a name: single spaces; text all in one case gets a
    capital at the start of each word and after a hyphen ("lee's summit" is
    "Lee's Summit", "winston-salem" is "Winston-Salem", "LISBON" is
    "Lisbon"). Words of 3 letters or fewer typed in capitals stay ("NYC").
    Mixed case stays as typed."""

    def part(p: str) -> str:
        if p.isupper() and len(p) <= 3:
            return p
        return p[:1].upper() + p[1:].lower()

    words = text.split()
    if not (text.islower() or text.isupper()):
        return " ".join(words)
    return " ".join("-".join(part(p) for p in w.split("-")) for w in words)


async def _real_city(place_id: str) -> tuple[str | None, bool]:
    """Google's city name for a place (None when Google names none) and
    whether Google failed, from the cache when Google answered in the last
    10 minutes. A failure is not kept."""
    hit = _city_cache.get(place_id, _now())
    if hit is not None:
        return hit[0], False
    if _no_city_cache.get(place_id, _now()) is not None:
        return None, False
    city, failed = await google_city(place_id)
    if city is not None:
        _city_cache.put(place_id, city, _now())
    elif not failed:
        _no_city_cache.put(place_id, None, _now())
    return city, failed


def _unique(places: list[NumberPlace]) -> list[NumberPlace]:
    seen: set[tuple[str, str | None]] = set()
    unique: list[NumberPlace] = []
    for place in places:
        key = (place.city.lower(), place.region)
        if key not in seen:
            seen.add(key)
            unique.append(place)
    return unique


def _stock_key(
    country: str, capabilities: list[str], place: NumberPlace
) -> tuple[str, tuple[str, ...], str, str | None]:
    return (country, tuple(sorted(capabilities)), place.city, place.region)


async def _in_stock(
    country: str,
    capabilities: list[str],
    providers: list[str],
    place: NumberPlace,
    asking: asyncio.Event,
) -> _Stock:
    """Whether some carrier has a local number in this place, and in which
    regions. ``asking`` is set once a slot is held and the carriers are
    asked. A carrier that fails makes the answer incomplete unless another
    found numbers and the failed one could add nothing: the place has a
    region already, or its country's numbers have none. An incomplete
    answer is not remembered, so the next search asks again."""
    key = _stock_key(country, capabilities, place)
    slots = _carrier_slots()
    await slots.acquire()
    # The slot is held until the carriers answer, even when the search
    # stopped waiting: a carrier call can run in a thread that cannot be
    # stopped, so the cap counts real work.
    try:
        asking.set()
        found, unavailable = await discover_stock(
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
        return _UNCHECKED
    finally:
        slots.release()
    regions = frozenset(found)
    settled = bool(regions) and (place.region is not None or country not in REGIONS)
    incomplete = bool(unavailable) and not settled
    if not incomplete:
        _stock_cache.put(key, regions, _now())
    return _Stock(regions, incomplete)


def _forget(task: asyncio.Task[_Stock]) -> None:
    _unwaited.discard(task)
    if not task.cancelled():
        # Read so asyncio does not log "exception was never retrieved".
        task.exception()


def _with_regions(place: NumberPlace, stock: _Stock, country: str) -> list[NumberPlace]:
    """A place found with no region, in a country whose numbers have one
    (US, Canada), becomes one place per region its numbers are in: "Austin"
    is "Austin, TX" and "Austin, MN". With no known region in its numbers it
    stays as it is: a quote takes a city alone. Other places stay as they
    are."""
    known = REGIONS.get(country)
    if place.region is not None or not known:
        return [place]
    regions = sorted(r for r in stock.regions if r in known)
    if not regions:
        return [place]
    return [
        NumberPlace(city=place.city, region=r, label=f"{place.city}, {r}")
        for r in regions
    ]


async def find_number_places(
    org: UUID,
    country: str,
    query: str,
    capabilities: list[str] | None = None,
    *,
    stock: bool = True,
) -> PlaceSearch:
    """Up to ``MAX_PLACES`` places in ``country`` that match ``query`` and
    have a local number with ``capabilities`` (default voice and SMS) in
    stock, in Google's order. When none of Google's places has stock, the
    text as typed is checked as an exact city name. ``country`` is an
    upper-case code the caller checked. ``stock=False``: Google's places as
    they are, with no carrier asked (see the module docstring)."""
    capabilities = list(dict.fromkeys(capabilities or DEFAULT_CAPABILITIES))
    # The same carriers POST /numbers/quotes asks: those whose own catalog
    # lists local numbers here, so a place shown here is searched there too.
    providers = [
        p
        for p in PROVIDERS
        if telephony_catalog.capabilities(country, _KIND, p) is not None
    ]
    if not providers:
        return PlaceSearch([], False)

    guesses, google_failed = await _guesses(query, country)
    if not stock:
        # A city part with no city named is left out: carriers rarely list
        # its own name.
        as_named = _unique([g.place for g in guesses if not g.needs_city])
        return PlaceSearch(as_named[:MAX_PLACES], google_failed)
    # Google's first place repeats what was typed: ask Google for its real
    # city now, to tell a nickname ("NYC") from a real town typed by its
    # name. A place
    # already known to have stock is a real town: no Google request. Google
    # gets a short time here; without its answer every place is checked.
    # The lookup of the echo's real city. It is not cancelled when the wait
    # below ends: the real city's check further down reads the same lookup,
    # so Google is asked once per search.
    naming: asyncio.Task[tuple[str | None, bool]] | None = None
    echo = guesses[0] if guesses else None
    if (
        echo is not None
        and echo.place_id
        and _normal(echo.place.city) == _normal(query)
        and not _known_in_stock(country, capabilities, echo.place)
    ):
        naming = asyncio.ensure_future(_real_city(echo.place_id))
        # Read when it ends, so an error nobody awaited is not lost.
        naming.add_done_callback(_read_result)
        try:
            await asyncio.wait([naming], timeout=_NAME_WAIT_SECONDS)
        except asyncio.CancelledError:
            naming.cancel()
            raise
        named = None
        if not naming.done():
            logger.warning(
                "number place search: Google did not name the real city in "
                "time: country=%s",
                country,
            )
        elif naming.exception() is not None:
            logger.warning(
                "number place search: real city lookup failed: country=%s",
                country,
                exc_info=naming.exception(),
            )
        else:
            named = naming.result()[0]
        nickname = named if named and _plain(named) != _plain(query) else None
        guesses = _closest(guesses, query, nickname)

    async def check(places: list[NumberPlace], seconds: float) -> list[_Stock]:
        """Checks ``places`` at once, waiting at most ``seconds``. A cached
        answer is read at once. A check not done in time counts as
        unchecked: one still waiting for a slot is cancelled; one already
        asking a carrier runs on and gives its slot back when it ends."""
        results: list[_Stock | None] = []
        for place in places:
            hit = _stock_cache.get(_stock_key(country, capabilities, place), _now())
            results.append(None if hit is None else _Stock(hit[0], False))
        to_ask = [(i, p) for i, p in enumerate(places) if results[i] is None]
        if not to_ask:
            return [r for r in results if r is not None]
        asking = [asyncio.Event() for _ in to_ask]
        tasks = [
            asyncio.ensure_future(
                _in_stock(country, capabilities, providers, place, flag)
            )
            for (_, place), flag in zip(to_ask, asking)
        ]
        try:
            await asyncio.wait(tasks, timeout=seconds)
        finally:
            # Also when this search is cancelled: nobody waits any more.
            for task, flag in zip(tasks, asking):
                if task.done():
                    continue
                if flag.is_set():
                    _unwaited.add(task)
                    task.add_done_callback(_forget)
                else:
                    task.cancel()
        late = sum(not t.done() or t.cancelled() for t in tasks)
        if late:
            logger.warning(
                "number place search: %d stock checks not done: country=%s",
                late,
                country,
            )
        # A check that ended cancelled (a carrier call cancelled under it)
        # or did not end in time is unchecked; this search goes on.
        for (i, _), task in zip(to_ask, tasks):
            done = task.done() and not task.cancelled()
            results[i] = task.result() if done else _UNCHECKED
        return [r if r is not None else _UNCHECKED for r in results]

    candidates = _unique([g.place for g in guesses])
    typed_city = _normal(query)
    # Google named a place by what was typed ("NYC"), or a city part whose
    # city it did not name (Brooklyn): the town or city Google puts it in
    # ("New York") is checked in its place in the list when it has no stock.
    # A real town typed by its name ("kingdom") costs one such lookup too:
    # Google names it a locality, the same as "NYC", so the two cannot be
    # told apart. A city is kept 10 minutes, a "no city" answer 1 minute.
    # The first place id for each place (Google can list one place twice),
    # so the echo's place is the one ``naming`` already asked about.
    needs: dict[tuple[str, str | None, str], str] = {}
    for g in guesses:
        if g.place_id and (g.needs_city or _normal(g.place.city) == typed_city):
            needs.setdefault((g.place.city, g.place.region, g.place.label), g.place_id)

    # Set once Google has named the real city (or named none), when its
    # stock check starts.
    city_named = asyncio.Event()

    async def real_place(
        echo: NumberPlace, seconds: float
    ) -> tuple[NumberPlace | None, _Stock, bool]:
        """The town or city Google puts ``echo`` in, as a place in the same
        region, and its stock, checked for at most ``seconds``; None when
        Google names no other city or it is already a candidate. Also
        whether Google failed."""
        try:
            place_id = needs[(echo.city, echo.region, echo.label)]
            if naming is not None and place_id == guesses[0].place_id:
                city, failed = await naming
            else:
                city, failed = await _real_city(place_id)
        finally:
            city_named.set()
        if city is None or _normal(city) == _normal(echo.city):
            return None, _UNCHECKED, failed
        real = NumberPlace(city=city, region=echo.region, label=echo.label)
        if any(
            _normal(c.city) == _normal(city) and c.region == real.region
            for c in candidates
        ):
            return None, _UNCHECKED, failed
        return real, (await check([real], seconds))[0], failed

    # Tasks ``stop`` has ended, so an error is logged once.
    stopped: set[asyncio.Task] = set()

    async def stop(task: asyncio.Task | None) -> None:
        """Cancels ``task`` and waits for it to end. A stock check it runs
        follows ``check``'s rules: one still asking a carrier runs on."""
        if task is None or task in stopped:
            return
        stopped.add(task)
        if not task.done():
            task.cancel()
            await asyncio.wait([task])
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "number place search: real city lookup failed: country=%s",
                country,
                exc_info=task.exception(),
            )

    # The first such place's city is asked for now, and checked as soon as
    # Google names it, next to the other checks, so it does not wait for
    # them. One such place per search.
    # A place already known to have stock needs no city: no Google request.
    first = next(
        (
            i
            for i, c in enumerate(candidates)
            if (c.city, c.region, c.label) in needs
            and not _known_in_stock(country, capabilities, c)
        ),
        None,
    )
    # It runs next to the first round, so it has as long as that round; the
    # search then waits for it at most the few seconds a late check gets.
    early = (
        asyncio.ensure_future(real_place(candidates[first], _CHECK_DEADLINE_SECONDS))
        if first is not None
        else None
    )
    try:
        # The checks' time starts once Google has answered.
        checks = await check(candidates, _CHECK_DEADLINE_SECONDS)
        # The real city counts only for a place with no stock found. A
        # place whose check did not finish still gets its real city (a
        # nickname or a city part, names carriers rarely list); the answer
        # then stays incomplete unless the real city has stock.
        at = next(
            (
                i
                for i, (c, stock) in enumerate(zip(candidates, checks))
                if (c.city, c.region, c.label) in needs and not stock.found
            ),
            None,
        )
        if at is not None and at == first:
            # Google's answer first (it has its own time limit), then the
            # real city's check gets the few late seconds, as when it ran
            # after the round: never less time than that.
            named = asyncio.ensure_future(city_named.wait())
            try:
                await asyncio.wait([early, named], return_when=asyncio.FIRST_COMPLETED)
            finally:
                named.cancel()
            done, _ = await asyncio.wait([early], timeout=_TYPED_DEADLINE_SECONDS)
            if early in done and early.exception() is None:
                real, real_stock, city_failed = early.result()
            else:
                # Not done in time, or it failed (logged by ``stop``): the
                # list may be short. Try again.
                await stop(early)
                real, real_stock, city_failed = None, _UNCHECKED, True
        else:
            # Not needed, or (rare) a later place needs it: ask for that one.
            await stop(early)
            real, real_stock, city_failed = (
                await real_place(candidates[at], _TYPED_DEADLINE_SECONDS)
                if at is not None
                else (None, _UNCHECKED, False)
            )
    finally:
        # Also when this search is cancelled: nothing is left running but
        # checks already asking a carrier.
        await stop(early)
        if naming is not None and not naming.done():
            # Nobody reads it any more.
            naming.cancel()
    google_failed = google_failed or city_failed
    if at is not None and real is not None:
        replaced = checks[at]
        candidates[at] = real
        checks[at] = (
            real_stock
            if real_stock.found
            else real_stock._replace(
                incomplete=real_stock.incomplete or replaced.incomplete
            )
        )
    # The exact text as typed, unless a place already checked is that same
    # city with no region (in any case or spacing). It is named as Google
    # writes it when Google knows that name, else by ``_typed_name``. The
    # carriers get that same name, so the place quotes what was checked. It
    # has its own few seconds.
    if not any(c.found for c in checks) and not any(
        _normal(c.city) == typed_city and c.region is None for c in candidates
    ):
        name = next(
            (g.place.city for g in guesses if _normal(g.place.city) == typed_city),
            _typed_name(query),
        )
        typed = NumberPlace(city=name, region=None, label=name)
        stock = (await check([typed], _TYPED_DEADLINE_SECONDS))[0]
        candidates.append(typed)
        checks.append(stock)
    places = [
        found
        for place, stock in zip(candidates, checks)
        if stock.found
        for found in _with_regions(place, stock, country)
    ]
    return PlaceSearch(
        places=_unique(places)[:MAX_PLACES],
        incomplete=google_failed or any(c.incomplete for c in checks),
    )
