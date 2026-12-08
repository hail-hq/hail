"""Live carrier inventory, prices and regulatory readiness. No country winners table."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from hailhq.core import telephony_catalog
from hailhq.core.carrier_offer import (
    Approval,
    CarrierOffer,
    cents,
)
from hailhq.core.carrier_routing import CARRIERS, carrier
from hailhq.core.schemas import NumberType

logger = logging.getLogger(__name__)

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
    """False for a US/CA toll-free number asked for SMS from a carrier Hail
    cannot verify toll-free texting with: that number could never text, so
    it is not offered. Calls-only searches keep every carrier."""
    return "sms" not in capabilities or not telephony_catalog.tollfree_sms_unverifiable(
        provider, country, kind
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
    most offers each carrier returns (None: its usual few)."""
    asked = [
        p
        for p in PROVIDERS
        if p in providers and toll_free_sms_ok(p, country, kind, capabilities)
    ]
    approvals = approvals or {}
    results = await asyncio.gather(
        *(
            carrier(p).offers(
                org,
                country,
                kind,
                capabilities,
                e164,
                area_code,
                city,
                region,
                approvals.get(p, []),
                contains,
                ends_with,
                count,
            )
            for p in asked
        ),
        return_exceptions=True,
    )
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
    return rank_offers(offers), unavailable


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
    results = await asyncio.gather(
        *(
            carrier(p).stock(country, kind, capabilities, city, region, count)
            for p in asked
        ),
        return_exceptions=True,
    )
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
            regions.extend(result)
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
