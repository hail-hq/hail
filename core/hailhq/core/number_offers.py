"""Live carrier inventory, prices and regulatory readiness. No country winners table."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple, TypeVar
from uuid import UUID

from hailhq.core import carrier_places, telephony_catalog
from hailhq.core.carrier_offer import (
    Approval,
    CarrierOffer,
    cents,
)
from hailhq.core.carrier_routing import CARRIERS, carrier
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NumberType

logger = logging.getLogger(__name__)

T = TypeVar("T")

__all__ = [
    "PROVIDERS",
    "CarrierOffer",
    "by_request_offers",
    "discover_offers",
    "discover_stock",
    "rank_offers",
    "toll_free_sms_ok",
]

# Every carrier, in the order ``CARRIERS`` lists them.
PROVIDERS = tuple(CARRIERS)


def toll_free_sms_ok(
    provider: str, country: str, kind: str, capabilities: list[str]
) -> bool:
    """False for a +1 toll-free number asked for SMS from a carrier Hail
    cannot verify toll-free texting with: that number could never text, so
    it is not offered. Calls-only searches keep every carrier."""
    return "sms" not in capabilities or not telephony_catalog.tollfree_sms_unverifiable(
        provider, country, kind
    )


def _title(name: str) -> str:
    """A carrier's place name ("ST. JOHN'S CITY") in the case carriers
    search by ("St. John's City"): a capital at the start of each word and
    after a hyphen only."""
    return " ".join(
        "-".join(p[:1].upper() + p[1:].lower() for p in word.split("-"))
        for word in name.split()
    )


def _spellings(provider: str, names: list[str]) -> list[str]:
    """How to ask ``provider`` for places a carrier lists as ``names``
    ("NEW YORK CITY"), each once, in order. Twilio writes zoned rate centers
    with "Zone" after the name ("New York City Zone", where Telnyx may write
    "ZN"), and has no list of its place names."""
    out: list[str] = []
    for name in names:
        title = _title(name)
        tries = [title]
        if provider == "twilio":
            words = title.split()
            if words and words[-1].casefold() == "zn":
                tries = [" ".join([*words[:-1], "Zone"])]
            elif "zone" not in {w.casefold() for w in words}:
                tries.append(f"{title} Zone")
        out.extend(t for t in tries if t not in out)
    return out


class CityAnswers(NamedTuple):
    # Each carrier's answer, in the order asked: its numbers, or its error.
    results: list[Any]
    # Carriers that found nothing under the city's name while the names
    # carriers use for it could not be read: their empty answer is not
    # known to be final.
    unsure: list[str]


async def _city_search(
    asked: list[str],
    country: str,
    city: str | None,
    region: str | None,
    search: Callable[[str, str | None], Awaitable[list[T]]],
    has_digits: bool,
) -> CityAnswers:
    """Each carrier's answer for a search, by ``city`` as given. For a US or
    Canadian city a carrier finds nothing under, also the other names
    carriers file it under (``carrier_places``: "NEW YORK CITY" for New
    York), one at a time, stopping at the first that finds numbers. When
    none finds numbers and one failed, the carrier counts as not answered
    (its failure): the name that failed could have had numbers.
    ``has_digits``: the search names digits (an area code, a number), not
    only a place."""
    results: list[list[T] | BaseException] = list(
        await asyncio.gather(*(search(p, city) for p in asked), return_exceptions=True)
    )
    empty = [i for i, r in enumerate(results) if isinstance(r, list) and not r]
    if not city or has_digits or not empty:
        return CityAnswers(results, [])
    names = await carrier_places.other_names(country, region, city)
    if names is None:
        return CityAnswers(results, [asked[i] for i in empty])
    if not names:
        return CityAnswers(results, [])

    async def again(p: str) -> list[T]:
        failure: Exception | None = None
        for place in _spellings(p, names):
            try:
                found = await search(p, place)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Carrier search under another place name failed: provider=%s",
                    p,
                    exc_info=True,
                )
                failure = exc
                continue
            if found:
                return found
        if failure is not None:
            raise failure
        return []

    retried = await asyncio.gather(
        *(again(asked[i]) for i in empty), return_exceptions=True
    )
    for i, result in zip(empty, retried):
        results[i] = result
    return CityAnswers(results, [])


def _has_state(
    country: str, city: str | None, searched: str | None, region: str | None
) -> bool:
    """False for a number found for a US or Canadian city, with no state
    asked, that the carrier gives no state for: such a row names the state
    or the country as its place ("NEW YORK" for anywhere in the state), not
    the city. With a state asked, the carrier filtered by it."""
    return (
        not city or country not in REGIONS or searched is not None or region is not None
    )


def rank_offers(
    offers: list[CarrierOffer], provider: str = "auto"
) -> list[CarrierOffer]:
    """Ready first; lowest remaining verification effort, then rental/setup cost.
    By-request offers (support orders them by hand) come after every offer
    that can be bought.

    Legally blocked stock is never recommended over activatable stock. Unknown
    prices/readiness are excluded by discovery, never interpreted as free/ready.
    """
    return sorted(
        (o for o in offers if provider == "auto" or o.provider == provider),
        key=lambda o: (
            o.by_request,
            o.readiness != "ready",
            (
                0
                if o.readiness == "ready"
                else {"none": 0, "information": 1, "documents": 2, "unknown": 3}[
                    o.regulatory_friction
                ]
            ),
            o.monthly_cents,
            o.setup_cents,
            o.provider != PROVIDERS[0],
            o.e164 or "",
        ),
    )


async def discover_offers(
    org: UUID,
    country: str,
    kind: NumberType,
    capabilities: list[str],
    e164: str | None = None,
    providers: list[str] | tuple[str, ...] = PROVIDERS,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    approvals: dict[str, list[Approval]] | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> tuple[list[CarrierOffer], list[str]]:
    """Live offers from ``providers`` (every carrier by default) and the
    carriers whose lookup failed. ``approvals`` is the org's approved Hail
    verifications per carrier (``approved_handles``). ``contains`` and
    ``ends_with`` are national digits every offer must have; ``count`` is the
    most offers each carrier returns (None: its usual few). With ``e164``,
    ``city`` is the number's own place (its offer's ``locality``): it helps a
    carrier find that number again, and filters nothing."""
    asked = [
        p
        for p in PROVIDERS
        if p in providers and toll_free_sms_ok(p, country, kind, capabilities)
    ]
    approvals = approvals or {}

    def search(p: str, place: str | None) -> Awaitable[list[CarrierOffer]]:
        return carrier(p).offers(
            org,
            country,
            kind,
            capabilities,
            e164,
            area_code,
            place,
            region,
            approvals.get(p, []),
            contains,
            ends_with,
            count,
        )

    answers = await _city_search(
        asked,
        country,
        city,
        region,
        search,
        has_digits=bool(e164 or area_code or contains or ends_with),
    )
    results = answers.results
    offers, unavailable = [], []
    for provider, result in zip(asked, results):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            logger.warning(
                "Carrier discovery failed: provider=%s", provider, exc_info=result
            )
            unavailable.append(provider)
        elif telephony_catalog.tollfree_sms_unverifiable(provider, country, kind):
            # The carrier sells SMS on it, but Hail cannot verify it for
            # toll-free texting: never show it as able to text.
            offers.extend(
                o.model_copy(
                    update={"capabilities": [c for c in o.capabilities if c != "sms"]}
                )
                for o in result
            )
        else:
            offers.extend(result)
    seen: set[tuple[str, str | None]] = set()
    kept = []
    for o in offers:
        key = (o.provider, o.e164)
        if o.e164 and key in seen:
            continue
        if not e164 and not _has_state(country, city, region, o.region):
            continue
        seen.add(key)
        kept.append(o)
    # Not known to be final: the names carriers use for the city could not
    # be read. Counted as not answered, so the caller can offer a retry.
    unavailable.extend(p for p in answers.unsure if p not in unavailable)
    return rank_offers(kept), unavailable


async def discover_stock(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    providers: list[str] | tuple[str, ...] = PROVIDERS,
    city: str | None = None,
    region: str | None = None,
    count: int | None = None,
) -> tuple[list[str | None], list[str]]:
    """Whether ``providers`` (every carrier by default) have numbers for
    this search, from each carrier's inventory search (``Carrier.stock``):
    the region of each number found (None for a number with no region), and
    the carriers whose search failed. No per-number rules are asked, so
    ``discover_offers`` can still drop a number found here. The same carriers as
    ``discover_offers``; ``count`` is the most numbers each carrier
    returns."""
    asked = [
        p
        for p in PROVIDERS
        if p in providers and toll_free_sms_ok(p, country, kind, capabilities)
    ]
    answers = await _city_search(
        asked,
        country,
        city,
        region,
        lambda p, place: carrier(p).stock(
            country, kind, capabilities, place, region, count
        ),
        has_digits=False,
    )
    results = answers.results
    regions: list[str | None] = []
    unavailable: list[str] = []
    for provider, result in zip(asked, results):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            logger.warning(
                "Carrier stock check failed: provider=%s", provider, exc_info=result
            )
            unavailable.append(provider)
        else:
            regions.extend(r for r in result if _has_state(country, city, region, r))
    # Not known to be final: the names carriers use for the city could not
    # be read. Counted as not answered, so the answer is not kept.
    unavailable.extend(p for p in answers.unsure if p not in unavailable)
    return regions, unavailable


def by_request_quotable(has: list[str], capabilities: list[str]) -> bool:
    """True when a by-request row, with these effective capabilities (see
    ``telephony_catalog.effective_capabilities``), can be quoted for these
    capabilities. Support orders only numbers that take calls. /quotes and
    /numbers/options share this."""
    return "voice" in has and all(c in has for c in capabilities)


def by_request_offers(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    configured: list[str] | tuple[str, ...] = PROVIDERS,
) -> list[CarrierOffer]:
    """One offer per carrier in ``configured`` that lists this kind of number
    by request only, from its catalog row. Support orders such a number by
    hand, so there is no number yet (``e164`` is None) and it cannot be
    bought through the API. The offer still gets a quote, so the customer can
    verify for it. Readiness here comes from the catalog alone; the caller
    marks it ready when the org already has an approved verification."""
    out: list[CarrierOffer] = []
    for name in PROVIDERS:
        if name not in configured or not toll_free_sms_ok(
            name, country, kind, capabilities
        ):
            continue
        row = telephony_catalog.by_request_row(country, kind, name)
        if row is None:
            continue
        has = telephony_catalog.effective_capabilities(row, name, country, kind)
        if not by_request_quotable(has, capabilities):
            continue
        needs = bool(row.get("verification_required"))
        out.append(
            CarrierOffer(
                provider=name,
                e164=None,
                country_code=country,
                number_type=kind,
                capabilities=[c for c in capabilities if c in has],
                **telephony_catalog.monthly_price(
                    name, cents(row["usd_per_month"]), capabilities
                ),
                setup_cents=cents(row.get("setup_usd") or 0),
                readiness="verification_required" if needs else "ready",
                regulatory_friction="unknown" if needs else "none",
                requirements=(
                    ["End-user registration (identity and address)"] if needs else []
                ),
                # The catalog does not say who may verify: either may.
                subject_types=["business", "person"] if needs else [],
                by_request=True,
            )
        )
    return out
