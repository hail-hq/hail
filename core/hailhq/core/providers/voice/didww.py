"""DIDWW carrier: offers, orders, registration outcome, release, call costs.

All HTTP goes through the ``didww`` SDK's low-level client with plain
JSON:API dicts, so tests mock at the ``requests`` boundary (``responses``)
and SDK drift shows up as test failures. The SDK is sync; every public
function here is ``async`` and runs its call in ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Literal, NamedTuple
from uuid import UUID

import requests
from didww.client import DidwwClient
from didww.configuration import Environment
from didww.exceptions import DidwwApiError
from hailhq.core.carrier_offer import (
    Approval,
    CarrierOffer,
    cents,
    has_digits,
    number_prefix,
)
from hailhq.core.config import settings
from hailhq.core.providers.verification.rejections import sentence
from hailhq.core.providers.voice.base import (
    CarrierNotConfigured,
    CarrierPreOrderError,
    CarrierRequestError,
    LegCost,
    LegRef,
    OrderState,
)
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NumberType

logger = logging.getLogger(__name__)

PROVIDER = "didww"

_ENVIRONMENTS = {
    "production": Environment.PRODUCTION,
    "sandbox": Environment.SANDBOX,
}


# Seconds before a DIDWW call gives up. The SDK sets no timeout of its own.
DIDWW_TIMEOUT_SECONDS = 20


class _TimeoutAdapter(requests.adapters.HTTPAdapter):
    """Adds ``DIDWW_TIMEOUT_SECONDS`` to every request that has none.
    ``requests`` passes ``timeout=None`` explicitly, so ``setdefault`` alone
    would never apply it."""

    def send(self, request, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = DIDWW_TIMEOUT_SECONDS
        return super().send(request, **kwargs)


@lru_cache(maxsize=2)
def _client_for(api_key: str, env: Environment) -> DidwwClient:
    client = DidwwClient(api_key=api_key, environment=env)
    # The SDK copies any Session passed in, so mount on its own session.
    client._session.mount("https://", _TimeoutAdapter())
    return client


def didww_client() -> DidwwClient:
    """The client for the configured environment, one per process so every
    call shares its connections. ``CarrierNotConfigured`` when the key is
    missing or the environment name is unknown."""
    if not settings.didww_api_key:
        raise CarrierNotConfigured("DIDWW is not configured (DIDWW_API_KEY)")
    env = _ENVIRONMENTS.get(settings.didww_environment)
    if env is None:
        raise CarrierNotConfigured(
            "DIDWW_ENVIRONMENT must be 'production' or 'sandbox'"
        )
    return _client_for(settings.didww_api_key, env)


def carrier_status(exc: DidwwApiError) -> int:
    """HTTP status of a DIDWW error; 502 when the SDK did not record one."""
    return exc.status_code or 502


_TYPE_NAMES = {
    "Local": "local",
    "National": "national",
    "Mobile": "mobile",
    "Toll-free": "toll_free",
}


def approved_address_ref(org: UUID, country: str, kind: str) -> str:
    """``external_reference_id`` the verification plug-in stamps on an
    address whose papers passed DIDWW's validation. No person reviews them."""
    return f"hail:{org}:{country}:{kind}"


@lru_cache(maxsize=64)
def lookup_ids(country: str) -> tuple[str | None, dict[str, str]]:
    """(country id, {hail number type: DIDWW group type id}). Cached per
    process; these ids never change."""
    client = didww_client()
    countries = client.get("countries", params={"filter[iso]": country})["data"]
    country_id = countries[0]["id"] if countries else None
    if not country_id:
        return None, {}
    types = {
        _TYPE_NAMES[t["attributes"]["name"]]: t["id"]
        for t in client.get("did_group_types")["data"]
        if t["attributes"]["name"] in _TYPE_NAMES
    }
    return country_id, types


@lru_cache(maxsize=1)
def country_names() -> tuple[tuple[str, str], ...]:
    """(two-letter code, name) of every country DIDWW knows, by name. Cached
    per process, like ``lookup_ids``."""
    rows = didww_client().get("countries")["data"]
    pairs = {r["attributes"]["iso"]: r["attributes"]["name"] for r in rows}
    return tuple(sorted(pairs.items(), key=lambda p: p[1]))


def _city_id(
    client: DidwwClient, country_id: str, country: str, city: str, region: str | None
) -> str | None:
    """DIDWW's id for a city name, or None. With ``region`` (a US/CA state
    code), only the city in that state: Phoenix exists in AZ and in OR."""
    # Without "include", DIDWW leaves out the city's region id.
    cities = client.get(
        "cities",
        params={
            "filter[country.id]": country_id,
            "filter[name]": city,
            "include": "region",
        },
    )["data"]
    if region:
        regions = client.get(
            "regions",
            params={
                "filter[country.id]": country_id,
                "filter[iso]": f"{country}-{region}",
            },
        )["data"]
        region_ids = {r["id"] for r in regions}
        cities = [
            c
            for c in cities
            if (c["relationships"].get("region", {}).get("data") or {}).get("id")
            in region_ids
        ]
    return cities[0]["id"] if cities else None


def _by_id(included: list[dict]) -> dict[tuple[str, str], dict]:
    return {(r["type"], r["id"]): r for r in included}


def _metered_sku(group: dict, index: dict) -> dict | None:
    for ref in group["relationships"].get("stock_keeping_units", {}).get("data", []):
        sku = index.get(("stock_keeping_units", ref["id"]))
        if sku and sku["attributes"].get("channels_included_count") == 0:
            return sku
    return None


def _friction(requirement: dict | None) -> Literal["information", "documents"]:
    attrs = (requirement or {}).get("attributes", {})
    qty = (
        attrs.get("personal_proof_qty", 0)
        + attrs.get("business_proof_qty", 0)
        + attrs.get("address_proof_qty", 0)
    )
    return "documents" if qty > 0 else "information"


def _subject_types(requirement: dict | None) -> list[str]:
    """Who may register for a number group, from its address requirement."""
    identity = (requirement or {}).get("attributes", {}).get("identity_type", "any")
    if identity == "personal":
        return ["person"]
    if identity == "business":
        return ["business"]
    return ["business", "person"]


class _Did(NamedTuple):
    """A number DIDWW has for sale, with its group and metered price."""

    number: str
    group: dict
    sku: dict
    monthly_cents: int


def _available_sync(
    client: DidwwClient,
    country: str,
    kind: NumberType,
    e164: str | None = None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> tuple[list[_Did], dict[tuple[str, str], dict]]:
    """DIDWW's numbers for this search that it can sell (an outbound-voice
    group with a positive metered price), up to ``count`` (one for a plain
    look), and the included records by (type, id). Only inventory requests:
    no registration lookups."""
    country_id, types = lookup_ids(country)
    type_id = types.get(kind)
    if not country_id or not type_id:
        return [], {}
    city_id = _city_id(client, country_id, country, city, region) if city else None
    if city and not city_id:
        return [], {}  # DIDWW does not know this city: no stock there.
    params = {
        "filter[country.id]": country_id,
        "filter[did_group_type.id]": type_id,
        "filter[did_group.features]": "voice_out",
        "include": (
            "did_group,did_group.stock_keeping_units,did_group.address_requirement,"
            "did_group.city,did_group.region"
        ),
        "page[size]": count or 3,
    }
    # DIDWW filters by "contains" only (its prefix filter is per NPA-NXX, one
    # id per call), and "contains" also matches mid-number and across the
    # country code. Results come back in random order, so ask for a bigger
    # page and keep only numbers that really match in the loop below. A digit
    # search wins the one filter; the area code is then checked in the loop.
    prefix = number_prefix(country, area_code) if area_code else None
    if e164:
        params["filter[number_contains]"] = e164.lstrip("+")
    elif contains or ends_with or prefix:
        params["filter[number_contains]"] = contains or ends_with or prefix.lstrip("+")
        params["page[size]"] = 50
    if city_id:
        params["filter[city.id]"] = city_id
    body = client.get("available_dids", params=params)
    index = _by_id(body.get("included", []))
    found: list[_Did] = []
    for did in body["data"]:
        number = "+" + did["attributes"]["number"]
        if e164 and number != e164:
            continue
        if prefix and not number.startswith(prefix):
            continue
        if not has_digits(number, contains, ends_with):
            continue
        group = index.get(
            ("did_groups", did["relationships"]["did_group"]["data"]["id"])
        )
        if not group or "voice_out" not in group["attributes"].get("features", []):
            continue
        sku = _metered_sku(group, index)
        if sku is None:
            continue
        monthly = cents(sku["attributes"]["monthly_price"])
        if monthly <= 0:
            continue
        found.append(_Did(number, group, sku, monthly))
        # A plain look (no count) keeps one offer, as before.
        if len(found) >= (count or 1):
            break
    return found, index


def _region_name(group: dict, index: dict, country: str) -> str | None:
    region_ref = group["relationships"].get("region", {}).get("data")
    region_row = index.get(("regions", region_ref["id"])) if region_ref else None
    region_attrs = region_row["attributes"] if region_row else {}
    # DIDWW names US states in full ("Arizona", iso "US-AZ"). Offers carry
    # the code there, like the other carriers; elsewhere the name.
    return (
        region_attrs.get("iso", "").partition("-")[2] or None
        if country in REGIONS
        else region_attrs.get("name")
    )


def _offers_sync(
    org: UUID,
    country: str,
    kind: NumberType,
    e164: str | None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    approvals: list[Approval] | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> list[CarrierOffer]:
    approvals = approvals or []
    client = didww_client()
    found, index = _available_sync(
        client,
        country,
        kind,
        e164=e164,
        area_code=area_code,
        city=city,
        region=region,
        contains=contains,
        ends_with=ends_with,
        count=count,
    )
    approved_ids: set[str] | None = None
    results: list[CarrierOffer] = []
    for number, group, sku, monthly in found:
        needs_registration = bool(group.get("meta", {}).get("needs_registration"))
        req_ref = group["relationships"].get("address_requirement", {}).get("data")
        requirement = (
            index.get(("address_requirements", req_ref["id"])) if req_ref else None
        )
        subject_types = _subject_types(requirement) if needs_registration else []
        wanted = [a for a in approvals if a.subject_type in subject_types]
        if wanted and approved_ids is None:
            # Every address of this org whose registration passed, person's
            # and business's alike: each approval is matched by its own id.
            approved_ids = {
                a["id"]
                for a in client.get(
                    "addresses",
                    params={
                        "filter[external_reference_id]": approved_address_ref(
                            org, country, kind
                        )
                    },
                )["data"]
            }
        valid = [
            a
            for a in wanted
            if a.address_id and a.address_id in (approved_ids or set())
        ]
        ready = not needs_registration or bool(valid)
        city_ref = group["relationships"].get("city", {}).get("data")
        city_row = index.get(("cities", city_ref["id"])) if city_ref else None
        results.append(
            CarrierOffer(
                provider=PROVIDER,
                e164=number,
                country_code=country,
                number_type=kind,
                capabilities=["voice"],
                monthly_cents=monthly,
                setup_cents=cents(sku["attributes"].get("setup_price") or 0),
                readiness="ready" if ready else "verification_required",
                regulatory_friction="none" if ready else _friction(requirement),
                requirements=(
                    [] if ready else ["End-user registration (identity and address)"]
                ),
                subject_types=subject_types,
                approvals=valid,
                locality=city_row["attributes"].get("name") if city_row else None,
                region=_region_name(group, index, country),
            )
        )
    return results


def _sells(capabilities: list[str]) -> bool:
    """Voice only: an ``sms`` request never gets a DIDWW number. Nothing
    without the outbound trunk either: a number that cannot dial is never
    sold."""
    return bool(
        settings.didww_api_key
        and settings.livekit_didww_sip_outbound_trunk_id
        and "sms" not in capabilities
    )


async def didww_stock(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    city: str | None = None,
    region: str | None = None,
    count: int | None = None,
) -> list[str | None]:
    """The region of each number DIDWW can sell for this search (None for
    a number with no region), from the inventory requests alone."""
    if not _sells(capabilities):
        return []

    def search() -> list[str | None]:
        found, index = _available_sync(
            didww_client(),
            country,
            kind,
            city=city,
            region=region,
            count=count,
        )
        return [_region_name(d.group, index, country) for d in found]

    return await asyncio.to_thread(search)


async def didww_offers(
    org: UUID,
    country: str,
    kind: NumberType,
    capabilities: list[str],
    e164: str | None = None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    approvals: list[Approval] | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> list[CarrierOffer]:
    """Live DIDWW inventory for one country and number type (see
    ``_sells``)."""
    if not _sells(capabilities):
        return []
    return await asyncio.to_thread(
        _offers_sync,
        org,
        country,
        kind,
        e164,
        area_code,
        None if e164 else city,  # The exact number is enough.
        region,
        approvals,
        contains,
        ends_with,
        count,
    )


def _find_available(client: DidwwClient, e164: str) -> tuple[str, str]:
    """(available_did id, metered sku id) for one exact number. Raises
    ``CarrierPreOrderError``: 410 when the number is gone, the carrier's
    status when the search itself failed. This inventory search runs
    before any order is placed, so the outcome is never ambiguous: no
    order exists yet and the caller can fail and refund immediately."""
    try:
        body = client.get(
            "available_dids",
            params={
                "filter[number_contains]": e164.lstrip("+"),
                "include": "did_group,did_group.stock_keeping_units",
                "page[size]": 10,
            },
        )
    except DidwwApiError as exc:
        raise CarrierPreOrderError(carrier_status(exc), detail=str(exc)) from None
    except requests.RequestException as exc:
        raise CarrierPreOrderError(502) from exc
    index = _by_id(body.get("included", []))
    for did in body["data"]:
        if "+" + did["attributes"]["number"] != e164:
            continue
        group = index.get(
            ("did_groups", did["relationships"]["did_group"]["data"]["id"])
        )
        sku = _metered_sku(group, index) if group else None
        if sku is not None:
            return did["id"], sku["id"]
    raise CarrierPreOrderError(410)


def _place_order_sync(number_id: UUID, e164: str) -> str:
    client = didww_client()
    available_id, sku_id = _find_available(client, e164)
    try:
        order = client.post(
            "orders",
            {
                "data": {
                    "type": "orders",
                    "attributes": {
                        "allow_back_ordering": False,
                        "external_reference_id": str(number_id),
                        "items": [
                            {
                                "type": "did_order_items",
                                "attributes": {
                                    "available_did_id": available_id,
                                    "sku_id": sku_id,
                                },
                            }
                        ],
                    },
                }
            },
        )
    except DidwwApiError as exc:
        raise CarrierRequestError(carrier_status(exc), detail=str(exc)) from None
    return order["data"]["id"]


async def place_didww_order(number_id: UUID, e164: str, address_id: str | None) -> str:
    """Order one exact number once; returns the DIDWW order id. Never
    retried. ``address_id`` is not sent: DIDWW links the registration to
    the DID after the order (see ``didww_order_outcome``)."""
    return await asyncio.to_thread(_place_order_sync, number_id, e164)


def _load_orders(
    client: DidwwClient, number_id: UUID, order_id: str | None
) -> list[dict]:
    """The stored order, or every order that carries our reference."""
    if order_id:
        return [client.get(f"orders/{order_id}")["data"]]
    # A crash after POST may lose the response. Recover by our reference.
    found = client.get(
        "orders",
        params={"filter[external_reference_id]": str(number_id), "page[size]": 10},
    )["data"]
    return [
        o
        for o in found
        if o["attributes"].get("external_reference_id") == str(number_id)
    ]


def _order_dids(client: DidwwClient, order_id: str) -> list[dict]:
    return client.get(
        "dids",
        params={
            "filter[order.id]": order_id,
            "include": "address_verification",
            "page[size]": 10,
        },
    )["data"]


def _holds(dids: list[dict], e164: str) -> dict | None:
    return next((d for d in dids if "+" + d["attributes"]["number"] == e164), None)


def _owner(client: DidwwClient, e164: str, orders: list[dict]) -> dict | None:
    """Of several orders with our reference, the one that bought ``e164``.
    None while no completed order holds the number."""
    for order in orders:
        if order["attributes"]["status"] == "completed" and _holds(
            _order_dids(client, order["id"]), e164
        ):
            return order
    return None


def _ensure_verification(client: DidwwClient, did: dict, address_id: str) -> dict:
    """The DID's address verification, created once when missing."""
    rel = did["relationships"].get("address_verification", {}).get("data")
    if rel:
        return client.get(f"address_verifications/{rel['id']}")["data"]
    address = client.get(f"addresses/{address_id}")["data"]
    return client.post(
        "address_verifications",
        {
            "data": {
                "type": "address_verifications",
                "attributes": {
                    "service_description": address["attributes"].get("description")
                    or ""
                },
                "relationships": {
                    "address": {"data": {"id": address_id, "type": "addresses"}},
                    "dids": {"data": [{"id": did["id"], "type": "dids"}]},
                },
            }
        },
    )["data"]


def _outcome_sync(
    e164: str, number_id: UUID, order_id: str | None, address_id: str | None
) -> tuple[OrderState, str | None, str | None]:
    client = didww_client()
    orders = _load_orders(client, number_id, order_id)
    if not orders:
        return "missing", None, None
    if len(orders) > 1:
        # The order id was lost and several orders carry our reference.
        if all(o["attributes"]["status"] == "canceled" for o in orders):
            return "failed", None, None
        owner = _owner(client, e164, orders)
        if owner is None:
            # DIDWW knows the order; which one is ours is not known yet.
            # Never 'missing' (same as Telnyx).
            return "pending", None, None
        orders = [owner]
    order = orders[0]
    order_id = order["id"]
    status = order["attributes"]["status"]
    if status == "canceled":
        return "failed", None, order_id
    if status != "completed":
        return "pending", None, order_id
    did = _holds(_order_dids(client, order_id), e164)
    if did is None:
        return "pending", None, order_id
    if not did["attributes"].get("awaiting_registration"):
        return "active", did["id"], order_id
    # From here the DID exists: a pending result carries its id so a timeout
    # can stop its renewal. The id is stored only on active/rejected.
    if not address_id:
        # Bought without an approved registration: nothing to file.
        return "pending", did["id"], order_id
    try:
        verification = _ensure_verification(client, did, address_id)
    except (DidwwApiError, requests.RequestException) as exc:
        # The DID exists, so the answer is 'pending' with its id, never an
        # error: a raised error reaches the reconciler without the id, and
        # its timeout would then refund the setup fee and leave the DID
        # renewing at DIDWW. Next poll tries again.
        logger.warning(
            # No traceback: the carrier's text can name the applicant.
            "didww registration of %s could not be filed or read; will retry: %s %s",
            did["id"],
            type(exc).__name__,
            carrier_status(exc) if isinstance(exc, DidwwApiError) else "",
        )
        return "pending", did["id"], order_id
    vstatus = verification["attributes"]["status"]
    if vstatus == "approved":
        return "active", did["id"], order_id
    if vstatus == "rejected":
        return "rejected_registration", did["id"], order_id
    return "pending", did["id"], order_id


async def didww_order_outcome(
    e164: str, number_id: UUID, order_id: str | None, address_id: str | None
) -> tuple[OrderState, str | None, str | None]:
    """Ask DIDWW what happened to an order. Holds no DB lock. Files the
    end-user registration once the DID exists. Errors before the DID is
    known propagate so the reconciler retries until the carrier's
    ``pending_timeout``; once the DID is known the answer is 'pending' with
    its id, so a timeout can stop its renewal."""
    return await asyncio.to_thread(_outcome_sync, e164, number_id, order_id, address_id)


def _terminate_sync(did_id: str) -> None:
    didww_client().patch(
        f"dids/{did_id}",
        {"data": {"id": did_id, "type": "dids", "attributes": {"terminated": True}}},
    )


async def terminate_did(did_id: str) -> None:
    """Stop renewal at the end of the billing cycle. DIDWW does not refund."""
    await asyncio.to_thread(_terminate_sync, did_id)


def rejected_address_ref(org: UUID, country: str, kind: str) -> str:
    """``external_reference_id`` of an address whose registration DIDWW
    rejected. Discovery only matches ``hail:``, so the org must register
    again before it can buy."""
    return f"hail-rejected:{org}:{country}:{kind}"


def set_address_ref(client: DidwwClient, address_id: str, ref: str) -> None:
    """Stamp ``external_reference_id`` on an address (approval or rejection)."""
    client.patch(
        f"addresses/{address_id}",
        {
            "data": {
                "id": address_id,
                "type": "addresses",
                "attributes": {"external_reference_id": ref},
            }
        },
    )


def _revoke_sync(address_id: str, org: UUID, country: str, kind: str) -> str | None:
    client = didww_client()
    set_address_ref(client, address_id, rejected_address_ref(org, country, kind))
    found = client.get(
        "address_verifications", params={"filter[address.id]": address_id}
    )["data"]
    rejected = [v for v in found if v["attributes"].get("status") == "rejected"]
    if not rejected:
        return None
    newest = max(rejected, key=lambda v: v["attributes"].get("created_at") or "")
    attrs = newest["attributes"]
    parts = [*(attrs.get("reject_reasons") or []), attrs.get("reject_comment") or ""]
    return " ".join(sentence(p) for p in parts if p and p.strip()) or None


async def revoke_registration(
    address_id: str, org: UUID, country: str, kind: str
) -> str | None:
    """Take back an approved registration DIDWW rejected, so the next quote
    asks for new papers. Returns DIDWW's rejection reason, or None. Errors
    propagate."""
    return await asyncio.to_thread(_revoke_sync, address_id, org, country, kind)


async def release_didww_number(resource_id: str) -> None:
    """Release an owned DIDWW number. ``CarrierNotConfigured`` when the key
    is missing; a 404 means it is already gone and is tolerated."""
    try:
        await terminate_did(resource_id)
    except DidwwApiError as exc:
        if carrier_status(exc) == 404:
            logger.warning(
                "didww terminate of %s returned 404; treating as already released",
                resource_id,
            )
            return
        raise


# -- carrier interface (core/hailhq/core/carrier_routing.py) ---------------


async def offers(
    org: UUID,
    country: str,
    kind: NumberType,
    capabilities: list[str],
    e164: str | None = None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    approvals: list[Approval] | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> list[CarrierOffer]:
    return await didww_offers(
        org,
        country,
        kind,
        capabilities,
        e164=e164,
        area_code=area_code,
        city=city,
        region=region,
        approvals=approvals,
        contains=contains,
        ends_with=ends_with,
        count=count,
    )


async def stock(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    city: str | None = None,
    region: str | None = None,
    count: int | None = None,
) -> list[str | None]:
    return await didww_stock(
        country, kind, capabilities, city=city, region=region, count=count
    )


async def place_order(number_id: UUID, offer: CarrierOffer) -> str:
    return await place_didww_order(number_id, offer.e164, offer.address_id)


async def order_outcome(
    e164: str, number_id: UUID, order_id: str | None, offer: CarrierOffer
) -> tuple[OrderState, str | None, str | None]:
    return await didww_order_outcome(e164, number_id, order_id, offer.address_id)


async def release(resource_id: str) -> None:
    await release_didww_number(resource_id)


async def revoke(offer: CarrierOffer, org: UUID) -> str | None:
    if not offer.address_id:
        return None
    return await revoke_registration(
        offer.address_id, org, offer.country_code, offer.number_type
    )


# -- inbound: assign the DID to the voice IN trunk pointed at LiveKit -------
# (docs/public/self-host/didww.md). ``DIDWW_VOICE_IN_TRUNK_ID`` is created once
# by the operator; Hail assigns a DID to it when the number routes calls to an
# agent and clears it when the agent is removed.
#
# A DID needs call capacity too: Hail buys the 0-channel (metered) plan, and
# DIDWW rejects every call to a DID with no capacity. Attaching also puts the
# DID in the account's capacity group with pay-per-minute channels (made once
# by the operator in the DIDWW panel, no monthly fee).


class _NoSuchDid(Exception):
    """The number is not on this DIDWW account (released, or never there).
    Not a ``CarrierNotConfigured``: that one tells the customer the server is
    not set up for inbound calls, which is not what a missing DID means."""


def _did_id_sync(resource_id: str | None, e164: str) -> str:
    """The DID's id: the stored resource id, else a lookup by number (rows
    registered by hand before Hail stored DID ids)."""
    if resource_id:
        return resource_id
    found = didww_client().get("dids", params={"filter[number]": e164.lstrip("+")})
    for did in found.get("data", []):
        if did.get("attributes", {}).get("number") == e164.lstrip("+"):
            return did["id"]
    raise _NoSuchDid(f"{e164} is not a DID on this DIDWW account")


def _set_voice_in_trunk_sync(
    did_id: str, trunk_id: str | None, capacity_group_id: str | None = None
) -> None:
    data = {"type": "voice_in_trunks", "id": trunk_id} if trunk_id else None
    relationships: dict = {"voice_in_trunk": {"data": data}}
    if capacity_group_id:
        relationships["shared_capacity_group"] = {
            "data": {"type": "shared_capacity_groups", "id": capacity_group_id}
        }
    didww_client().patch(
        f"dids/{did_id}",
        {"data": {"id": did_id, "type": "dids", "relationships": relationships}},
    )


def _channels(group: dict | None) -> int:
    """Calls a capacity group can carry at once: pay-per-minute plus shared."""
    attrs = (group or {}).get("attributes") or {}
    return (attrs.get("metered_channels_count") or 0) + (
        attrs.get("shared_channels_count") or 0
    )


def _capacity_group_sync(did_id: str) -> str | None:
    """The capacity group to put the DID in, or None to leave it as it is.

    A DID already in a group with channels keeps it: an operator may have
    given it paid shared channels. Otherwise the account's group with the
    most pay-per-minute channels (sorted by id on a tie, so the pick is
    stable). Without one, no DIDWW number Hail sells can take a call."""
    client = didww_client()
    # DIDWW returns a relationship's data only when it is included.
    did = client.get(f"dids/{did_id}", params={"include": "shared_capacity_group"})
    current = (
        (did["data"].get("relationships") or {}).get("shared_capacity_group") or {}
    ).get("data")
    if current:
        group = next(
            (
                i
                for i in did.get("included", [])
                if i.get("type") == current.get("type")
                and i.get("id") == current.get("id")
            ),
            None,
        )
        if _channels(group) > 0:
            return None
    groups = client.get("shared_capacity_groups", params={"page[size]": 100}).get(
        "data", []
    )
    metered = [
        (-((g.get("attributes") or {}).get("metered_channels_count") or 0), g["id"])
        for g in groups
    ]
    metered = [m for m in metered if m[0] < 0]
    if not metered:
        raise CarrierNotConfigured(
            "DIDWW has no capacity group with pay-per-minute channels"
        )
    return min(metered)[1]


async def attach_inbound_number(resource_id: str | None, e164: str) -> None:
    if not settings.didww_voice_in_trunk_id:
        raise CarrierNotConfigured("DIDWW_VOICE_IN_TRUNK_ID is not set")

    def attach() -> None:
        did_id = _did_id_sync(resource_id, e164)
        _set_voice_in_trunk_sync(
            did_id, settings.didww_voice_in_trunk_id, _capacity_group_sync(did_id)
        )

    try:
        await asyncio.to_thread(attach)
    except DidwwApiError as exc:
        raise CarrierRequestError(carrier_status(exc)) from exc
    except _NoSuchDid as exc:
        raise CarrierRequestError(404) from exc


async def detach_inbound_number(resource_id: str | None, e164: str) -> None:
    def detach() -> None:
        try:
            did_id = _did_id_sync(resource_id, e164)
        except _NoSuchDid:
            return  # already gone from the account; a missing API key still raises
        try:
            _set_voice_in_trunk_sync(did_id, None)
        except DidwwApiError as exc:
            if carrier_status(exc) != 404:
                raise

    try:
        await asyncio.to_thread(detach)
    except DidwwApiError as exc:
        raise CarrierRequestError(carrier_status(exc)) from exc


# Written by the server, rejected on a write (400 Param not allowed).
_READ_ONLY_SIP_ATTRS = frozenset({"incoming_auth_username", "incoming_auth_password"})


def _voice_in_sip_attrs_sync(trunk_id: str) -> dict:
    """The trunk's writable SIP configuration; raises when it is not a SIP
    trunk. Read only."""
    trunk = didww_client().get(f"voice_in_trunks/{trunk_id}")["data"]
    config = (trunk.get("attributes") or {}).get("configuration") or {}
    if config.get("type") != "sip_configurations":
        raise CarrierNotConfigured(
            f"DIDWW voice IN trunk {trunk_id} is not a SIP trunk"
        )
    return {
        k: v
        for k, v in (config.get("attributes") or {}).items()
        if k not in _READ_ONLY_SIP_ATTRS
    }


def _set_voice_in_trunk_auth_sync(
    trunk_id: str, current: dict, username: str, password: str
) -> None:
    """Digest credentials DIDWW answers LiveKit's challenge with. The PATCH
    sends the trunk's whole SIP configuration (``current``, from
    ``_voice_in_sip_attrs_sync``) back with the three auth fields changed:
    DIDWW's docs do not say a partial configuration keeps the rest (host,
    port, transport). Read back afterwards; a mismatch raises."""
    client = didww_client()
    attrs = dict(current)
    attrs.update(auth_enabled=True, auth_user=username, auth_password=password)
    client.patch(
        f"voice_in_trunks/{trunk_id}",
        {
            "data": {
                "id": trunk_id,
                "type": "voice_in_trunks",
                "attributes": {
                    "configuration": {
                        "type": "sip_configurations",
                        "attributes": attrs,
                    }
                },
            }
        },
    )
    after = client.get(f"voice_in_trunks/{trunk_id}")["data"]
    got = ((after.get("attributes") or {}).get("configuration") or {}).get(
        "attributes"
    ) or {}
    if not got.get("auth_enabled") or got.get("auth_user") != username:
        raise CarrierNotConfigured(
            f"DIDWW voice IN trunk {trunk_id} did not keep the credentials"
        )
    kept = ("host", "port", "transport_protocol_id")
    # Only keys that were set before the write: DIDWW may fill a default.
    if any(
        attrs.get(key) is not None and str(got.get(key)) != str(attrs.get(key))
        for key in kept
    ):
        raise CarrierNotConfigured(
            f"DIDWW voice IN trunk {trunk_id} changed its host, port or transport"
        )


def _require_voice_in_auth(username: str, password: str) -> None:
    if not settings.didww_voice_in_trunk_id:
        raise CarrierNotConfigured("DIDWW_VOICE_IN_TRUNK_ID is not set")
    if not username or not password:
        raise CarrierNotConfigured("DIDWW inbound username or password is empty")


async def check_voice_in_trunk(username: str, password: str) -> dict:
    """Every check of ``set_voice_in_trunk_auth`` that can fail before it
    writes: the settings, and a read of ``DIDWW_VOICE_IN_TRUNK_ID`` that must
    be a SIP trunk. Changes nothing. Returns the trunk's writable SIP
    configuration for ``set_voice_in_trunk_auth``."""
    _require_voice_in_auth(username, password)
    try:
        return await asyncio.to_thread(
            _voice_in_sip_attrs_sync, settings.didww_voice_in_trunk_id
        )
    except DidwwApiError as exc:
        raise CarrierRequestError(carrier_status(exc)) from exc
    except requests.RequestException as exc:
        raise CarrierRequestError(502) from exc


async def set_voice_in_trunk_auth(
    username: str, password: str, current: dict | None = None
) -> None:
    """Set digest credentials on ``DIDWW_VOICE_IN_TRUNK_ID`` so DIDWW can
    answer the DIDWW LiveKit inbound trunk's challenge. Operator step, run
    by scripts/ops/sip_trunks.py, never per call or per number. ``current``
    is what ``check_voice_in_trunk`` returned; without it the trunk is read
    first."""
    _require_voice_in_auth(username, password)
    if current is None:
        current = await check_voice_in_trunk(username, password)
    try:
        await asyncio.to_thread(
            _set_voice_in_trunk_auth_sync,
            settings.didww_voice_in_trunk_id,
            current,
            username,
            password,
        )
    except DidwwApiError as exc:
        raise CarrierRequestError(carrier_status(exc)) from exc
    except requests.RequestException as exc:
        raise CarrierRequestError(502) from exc


# --- call costs: DIDWW has no per-call lookup, so one outbound CDR export
# covers every leg asked about. Voice IN legs are not in it: they stay
# unpriced. The export is ready within seconds; one that is not ready after
# EXPORT_WAIT_SECONDS raises, so its legs are asked about again next pass.

EXPORT_WAIT_SECONDS = 60
EXPORT_MARGIN = timedelta(minutes=10)


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ExportNotReady(Exception):
    """DIDWW did not finish the CDR export in time; ask again next pass."""


def _cdr_rows(client: DidwwClient, start: datetime, end: datetime) -> list[dict]:
    body = client.post(
        "exports",
        {
            "data": {
                "type": "exports",
                "attributes": {
                    "export_type": "cdr_out",
                    "filters": {"from": _iso(start), "to": _iso(end)},
                },
            }
        },
    )
    export_id = body["data"]["id"]
    deadline = time.monotonic() + EXPORT_WAIT_SECONDS
    while True:
        attrs = client.get(f"exports/{export_id}")["data"]["attributes"]
        if attrs.get("status") == "completed" and attrs.get("url"):
            break
        if time.monotonic() > deadline:
            raise ExportNotReady(export_id)
        time.sleep(3)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cdr.csv")
        client.download_and_decompress_export(attrs["url"], path)
        with open(path, newline="") as f:
            return list(csv.DictReader(f))


def _leg_costs_sync(legs: list[LegRef]) -> dict[UUID, LegCost]:
    wanted = {
        leg.sip_call_id: leg
        for leg in legs
        if leg.direction == "outbound" and leg.sip_call_id
    }
    if not wanted:
        return {}
    start = min(leg.joined_at for leg in wanted.values()) - EXPORT_MARGIN
    end = max(leg.left_at or leg.joined_at for leg in wanted.values()) + EXPORT_MARGIN
    # DIDWW refuses an export that ends in the future.
    end = min(end, datetime.now(timezone.utc) - timedelta(seconds=5))
    found: dict[UUID, LegCost] = {}
    for row in _cdr_rows(didww_client(), start, end):
        leg = wanted.get(row.get("Call ID") or "")
        charged = row.get("Charged (USD)")
        if leg is None or charged in (None, ""):
            continue
        seconds = row.get("Billing Duration (sec)")
        rate = row.get("Rate (USD)")
        # One odd row must not fail the whole export for every leg.
        try:
            row_cost = LegCost(
                Decimal(charged),
                int(Decimal(seconds)) if seconds else None,
                Decimal(rate) if rate else None,
            )
        except (ArithmeticError, ValueError):
            logger.warning("didww cdr row for %s is not a number", leg.sip_call_id)
            continue
        # A leg with several rows (a reroute) costs the sum of them.
        if (seen := found.get(leg.id)) is not None:
            row_cost = LegCost(
                seen.usd + row_cost.usd,
                (
                    (seen.billed_seconds or 0) + (row_cost.billed_seconds or 0)
                    if seen.billed_seconds is not None
                    or row_cost.billed_seconds is not None
                    else None
                ),
                seen.usd_per_minute,
            )
        found[leg.id] = row_cost
    return found


async def leg_costs(legs: list[LegRef]) -> dict[UUID, LegCost]:
    try:
        return await asyncio.to_thread(_leg_costs_sync, legs)
    except DidwwApiError as exc:
        raise CarrierRequestError(carrier_status(exc)) from exc
