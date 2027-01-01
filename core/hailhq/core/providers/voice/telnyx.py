"""Telnyx number inventory discovery, order placement, order lookup, release
and call costs."""

import asyncio
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import httpx
import phonenumbers
from hailhq.core.carrier_offer import (
    FILTERED_FETCH,
    Approval,
    CarrierOffer,
    cents,
    has_digits,
)
from hailhq.core.config import settings
from hailhq.core.providers.telnyx import (
    TelnyxClient,
    get_http_client,
    path_id,
    subject_types_for,
)
from hailhq.core.providers.voice.base import (
    CarrierNotConfigured,
    CarrierRequestError,
    LegCost,
    LegRef,
    OrderState,
    gather_leg_costs,
)
from hailhq.core.schemas import NumberType
from hailhq.core.telephony_catalog import business_only, monthly_price
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class NumberQuote(BaseModel):
    """Carrier costs, not customer prices or a guarantee of activation."""

    e164: str
    country_code: str
    number_type: NumberType
    capabilities: list[str]
    upfront_cost: Decimal = Field(ge=0, allow_inf_nan=False)
    monthly_cost: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    locality: str | None = None
    region: str | None = None
    # The number is in a range that is not the listing country's own: a +1
    # toll-free number, or +590, which Guadeloupe and Saint Barthelemy share.
    # Its rules can differ from the country's.
    other_range: bool = False


# Telnyx error code -> detail prefix that means "no stock", not an outage.
# 10031 comes back when a filter (such as an area code) matches no numbers.
_EMPTY_INVENTORY = {
    "10015": "No coverage found in the specified country",
    "10031": "No numbers found for the given filters",
}


# Lookups of single numbers' own rules at once for the whole process, so a few
# people listing shared ranges (Canadian toll-free) at once stay under Telnyx's
# limit (50 requests a second). One per event loop.
_OWN_RULES_AT_ONCE = 20
_own_rules: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _own_rules_slots() -> asyncio.Semaphore:
    global _own_rules
    loop = asyncio.get_running_loop()
    if _own_rules is None or _own_rules[0] is not loop:
        _own_rules = (loop, asyncio.Semaphore(_OWN_RULES_AT_ONCE))
    return _own_rules[1]


def _own_range(e164: str, country: str) -> bool:
    """Whether the number is in a range only this country uses. A +1 area
    code belongs to one country (toll-free counts as the US). Any other
    calling code that countries share counts as its main country's: Telnyx
    lists +590 numbers under Saint Barthelemy and gives them Guadeloupe's
    rules."""
    number = phonenumbers.parse(e164, None)
    code = number.country_code
    return phonenumbers.region_code_for_number(number) == country and (
        code == 1 or phonenumbers.region_code_for_country_code(code) == country
    )


def _no_stock(error: object) -> bool:
    if not isinstance(error, dict):
        return False
    prefix = _EMPTY_INVENTORY.get(str(error.get("code")))
    return prefix is not None and str(error.get("detail") or "").startswith(prefix)


class TelnyxNumberDiscovery:
    """Uses an injected async client; the caller owns its lifetime.

    Read-only: inventory presence does not establish regulatory eligibility,
    outbound calling eligibility, or configured SIP routing. Ordering lives in
    ``place_number_order``.
    """

    def __init__(self, api_key: str, client: httpx.AsyncClient) -> None:
        if not api_key.strip():
            raise ValueError("Telnyx API key is required")
        self._api_key = api_key
        self._client = client

    async def search(
        self,
        country_code: str,
        number_type: NumberType,
        capabilities: list[str],
        limit: int = 20,
        *,
        e164: str | None = None,
        city: str | None = None,
        **filters: str | None,
    ) -> list[NumberQuote]:
        """Numbers in stock. For one exact number (``e164``), ``city`` is
        where a search found it: a hint, not a filter."""
        if not e164:
            return await self._search(
                country_code, number_type, capabilities, limit, city=city, **filters
            )
        found = await self._search(
            country_code, number_type, capabilities, limit, e164=e164
        )
        if found:
            return found
        # In some countries Telnyx answers a search by digits with other
        # numbers, or with none, while the number is still in its lists. Look
        # there before calling it gone. A failure is raised: it does not say
        # the number is gone. A refused filter (a place Telnyx cannot read) is
        # no failure: it is refused every time, and would block the purchase
        # for good. The other searches then decide.
        national = phonenumbers.national_significant_number(
            phonenumbers.parse(e164, None)
        )
        lists = await asyncio.gather(
            self._search(country_code, number_type, capabilities, 100, city=city),
            self._search(
                country_code, number_type, capabilities, 100, area_code=national[:5]
            ),
            return_exceptions=True,
        )
        for numbers in lists:
            if not isinstance(numbers, BaseException):
                for quote in numbers:
                    if quote.e164 == e164:
                        return [quote]
        for numbers in lists:
            if not isinstance(numbers, BaseException):
                continue
            if not (
                isinstance(numbers, httpx.HTTPStatusError)
                and numbers.response.status_code in (400, 422)
            ):
                raise numbers
            logger.warning(
                "Telnyx refused a list search for an exact number: status=%s",
                numbers.response.status_code,
            )
        return []

    async def _search(
        self,
        country_code: str,
        number_type: NumberType,
        capabilities: list[str],
        limit: int = 20,
        *,
        e164: str | None = None,
        area_code: str | None = None,
        city: str | None = None,
        region: str | None = None,
        contains: str | None = None,
        ends_with: str | None = None,
    ) -> list[NumberQuote]:
        country_code = country_code.upper()
        if (
            len(country_code) != 2
            or not country_code.isascii()
            or not country_code.isalpha()
        ):
            raise ValueError("Use a two-letter country code")
        if not 1 <= limit <= 100:
            raise ValueError("Limit must be between 1 and 100")
        requested = set(capabilities)
        if not requested or not requested <= {"voice", "sms", "mms", "fax"}:
            raise ValueError("Unsupported or empty capability selection")
        params = {
            "filter[country_code]": country_code,
            "filter[phone_number_type]": number_type,
            "filter[features]": ",".join(sorted(requested)),
            "filter[limit]": str(limit),
            "filter[best_effort]": "false",
        }
        if e164:
            national = phonenumbers.national_significant_number(
                phonenumbers.parse(e164, None)
            )
            if country_code in ("US", "CA") and len(national) == 10:
                params["filter[national_destination_code]"] = national[:3]
                national = national[3:]
            params["filter[phone_number][ends_with]"] = national
        elif contains or ends_with:
            digits = contains or ends_with
            # With a national destination code, Telnyx matches patterns on
            # the 7 subscriber digits only, so "contains" then misses digits
            # that run into the area code. A longer search is checked on the
            # results below.
            if (
                country_code in ("US", "CA")
                and area_code
                and len(area_code) >= 3
                and len(digits) <= 7
            ):
                params["filter[national_destination_code]"] = area_code[:3]
            key = "contains" if contains else "ends_with"
            params[f"filter[phone_number][{key}]"] = digits
        elif area_code:
            if country_code in ("US", "CA") and len(area_code) >= 3:
                # Telnyx applies number patterns to the subscriber digits
                # when a national destination code is selected.
                params["filter[national_destination_code]"] = area_code[:3]
                if len(area_code) > 3:
                    params["filter[phone_number][starts_with]"] = area_code[3:]
            else:
                params["filter[phone_number][starts_with]"] = area_code
        if city:
            params["filter[locality]"] = city
        if region:
            params["filter[administrative_area]"] = region
        try:
            # Several searches run at once (a place search checks a few
            # places): a short rate limit is waited out once.
            data = await TelnyxClient(self._api_key, self._client).request(
                "GET",
                "/available_phone_numbers",
                params=params,
                retry_rate_limit=True,
            )
        except httpx.HTTPStatusError as exc:
            # HTTPStatusError retains the raw body. Only explicit no-coverage
            # responses become empty inventory; other errors stay errors.
            try:
                body = exc.response.json()
            except ValueError:
                body = None
            errors = body.get("errors") if isinstance(body, dict) else None
            if (
                exc.response.status_code == 400
                and isinstance(errors, list)
                and errors
                and all(_no_stock(error) for error in errors)
            ):
                # Keep the transport's HTTP status, but explain this handled
                # empty result in the same trace. Never retain the carrier's
                # raw text or the requested phone number/place filters.
                codes = sorted({str(error["code"]) for error in errors})
                logger.info(
                    "Number search returned an expected empty result",
                    extra={
                        "number_search_outcome": {
                            ("10015",): "no_coverage",
                            ("10031",): "no_inventory",
                        }.get(tuple(codes), "mixed"),
                        "number_search_country": country_code,
                        "number_search_type": number_type,
                        "number_search_capabilities": sorted(requested),
                        "carrier": "telnyx",
                        "carrier_error_codes": codes,
                    },
                )
                return []
            raise
        quotes = []
        for item in data["data"]:
            if e164 and item["phone_number"] != e164:
                continue
            if area_code and not phonenumbers.national_significant_number(
                phonenumbers.parse(item["phone_number"], None)
            ).startswith(area_code):
                continue
            if not has_digits(item["phone_number"], contains, ends_with):
                continue
            available = {feature["name"] for feature in item.get("features", [])}
            if item.get("best_effort") or not requested <= available:
                continue
            cost = item.get("cost_information")
            if not cost:
                continue  # Unknown costs must never become a zero-cost offer.
            where = {
                r.get("region_type"): r.get("region_name")
                for r in item.get("region_information") or []
                if isinstance(r, dict)
            }
            filed_under = {
                r.get("region_name")
                for r in item.get("region_information") or []
                if isinstance(r, dict) and r.get("region_type") == "country_code"
            }
            quotes.append(
                NumberQuote(
                    e164=item["phone_number"],
                    country_code=country_code,
                    number_type=number_type,
                    capabilities=sorted(available),
                    upfront_cost=cost["upfront_cost"],
                    monthly_cost=cost["monthly_cost"],
                    currency=cost["currency"],
                    # Telnyx names places in capitals, some with the
                    # country: "PHOENIX", "LONDON, GB".
                    locality=(where.get("location") or "").split(",")[0].title()
                    or None,
                    region=where.get("state"),
                    other_range=bool(filed_under - {country_code})
                    or not _own_range(item["phone_number"], country_code),
                )
            )
        return quotes


def _can_route(capabilities: list[str]) -> bool:
    """Whether this deployment can carry what was asked on Telnyx: voice
    needs the SIP trunk, sms needs the webhook key."""
    if not settings.telnyx_api_key:
        return False
    if "voice" in capabilities and not all(
        (
            settings.telnyx_connection_id,
            settings.livekit_telnyx_sip_outbound_trunk_id,
            settings.telnyx_sip_username,
        )
    ):
        return False
    return "sms" not in capabilities or bool(settings.telnyx_public_key)


async def _priced_quotes(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    client: httpx.AsyncClient,
    e164: str | None = None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> list[tuple[NumberQuote, int]]:
    """Telnyx's numbers for this search with their monthly price in cents,
    from the inventory request alone: no rules lookups. Empty when this
    deployment cannot route what was asked."""
    if not _can_route(capabilities):
        return []
    quotes = await TelnyxNumberDiscovery(settings.telnyx_api_key, client).search(
        country,
        kind,
        capabilities,
        # A digit search drops some numbers itself (an area code outside
        # US/CA, a pattern longer than the subscriber digits): ask for more.
        limit=FILTERED_FETCH if contains or ends_with else count or 3,
        e164=e164,
        area_code=area_code,
        city=city,
        region=region,
        contains=contains,
        ends_with=ends_with,
    )
    # Only USD offers with a positive monthly price count; a zero or
    # sub-cent price must skip this offer, not fail the whole carrier.
    priced = [(q, cents(q.monthly_cost)) for q in quotes]
    return [(q, m) for q, m in priced if q.currency == "USD" and m > 0]


async def place_names(
    country: str, region: str, client: httpx.AsyncClient | None = None
) -> dict[str, int]:
    """Telnyx's place names for local numbers in a US state or Canadian
    province (``GET /inventory_coverage``, grouped by locality), with how
    many numbers each has. Raises when Telnyx does not answer."""
    api = TelnyxClient(client=client or get_http_client())
    names: dict[str, int] = {}
    page = 1
    while True:
        body = await api.request(
            "GET",
            "/inventory_coverage",
            params={
                "filter[country_code]": country,
                "filter[administrative_area]": region,
                "filter[groupBy]": "locality",
                "filter[phone_number_type]": "local",
                "filter[count]": "true",
                "page[size]": "250",
                "page[number]": str(page),
            },
            retry_rate_limit=True,
        )
        for row in body.get("data") or []:
            name = row.get("group")
            if isinstance(name, str) and name:
                names[name] = names.get(name, 0) + int(row.get("count") or 0)
        if page >= int((body.get("meta") or {}).get("total_pages") or 1):
            return names
        page += 1


async def telnyx_stock(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    client: httpx.AsyncClient,
    city: str | None = None,
    region: str | None = None,
    count: int | None = None,
) -> list[str | None]:
    """The region of each number Telnyx has for this search (None for a
    number with no region), from the inventory request alone. ``offers``
    can still drop a number for its rules."""
    priced = await _priced_quotes(
        country, kind, capabilities, client, city=city, region=region, count=count
    )
    return [q.region for q, _ in priced]


async def telnyx_offers(
    org: UUID,
    country: str,
    kind: NumberType,
    capabilities: list[str],
    client: httpx.AsyncClient,
    e164: str | None = None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    approvals: list[Approval] | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> list[CarrierOffer]:
    """Live Telnyx inventory. ``approvals`` are the org's approved Hail
    verifications; one counts while its requirement group is still approved
    at Telnyx for this country and type, answers every rule of the number,
    and is of a subject type that can meet those rules."""
    approvals = approvals or []
    # Only a company may buy here (telephony_catalog._BUSINESS_ONLY): a
    # person's approved group must not make the offer ready.
    company_only = business_only("telnyx", country, kind)
    # Store only what was requested and what this deployment can route: voice
    # needs the SIP trunk, sms needs the webhook key (``_can_route``).
    routable = {"voice", "sms"}
    if not _can_route(capabilities):
        return []
    api = TelnyxClient(client=client)

    async def rules_asked(number: str | None) -> list[dict]:
        # A list asks once, by country and type: Telnyx gives each number of
        # the country's own ranges the same rules. One exact number (the check
        # before a purchase) asks for its own, and so does a listed number of
        # another country's range. Telnyx refuses (400) a phone number
        # together with a requirement group, so this asks for every rule, and
        # they are compared below with what each approved group answers.
        about = (
            {"filter[phone_number]": number}
            if number
            else {
                "filter[country_code]": country,
                "filter[phone_number_type]": kind,
            }
        )
        return (
            await api.request(
                "GET",
                "/regulatory_requirements",
                params={**about, "filter[action]": "ordering"},
                retry_rate_limit=True,
            )
        )["data"]

    async def groups_asked() -> list[dict]:
        if not approvals:
            return []
        return (
            await api.request(
                "GET",
                "/requirement_groups",
                params={
                    "filter[country_code]": country,
                    "filter[phone_number_type]": kind,
                    "filter[action]": "ordering",
                    "filter[status]": "approved",
                    "filter[customer_reference]": f"hail-{org}",
                },
                retry_rate_limit=True,
            )
        )["data"]

    # Side by side: none needs another's answer. With no numbers, or a failed
    # number search, nothing waits for the other two: they are stopped, so
    # none is left running.
    asked_beside = [
        asyncio.create_task(rules_asked(e164)),
        asyncio.create_task(groups_asked()),
    ]
    try:
        priced = await _priced_quotes(
            country,
            kind,
            capabilities,
            client,
            e164=e164,
            area_code=area_code,
            city=city,
            region=region,
            contains=contains,
            ends_with=ends_with,
            count=count,
        )
        if not priced:
            return []
        rules, groups = await asyncio.gather(*asked_beside, return_exceptions=True)
    finally:
        for task in asked_beside:
            task.cancel()
        await asyncio.gather(*asked_beside, return_exceptions=True)
    if isinstance(groups, BaseException):
        raise groups
    # Approved group id -> the requirement ids it answers.
    approved: dict[str, set[str]] = {
        g["id"]: {r["requirement_id"] for r in g.get("regulatory_requirements") or []}
        for g in groups
        if g.get("customer_reference") == f"hail-{org}"
        and g.get("status") == "approved"
        and g.get("country_code") == country
        and g.get("phone_number_type") == kind
        and g.get("action") == "ordering"
    }

    async def rules_for(q: NumberQuote) -> list[dict]:
        # The country's rules do not hold for a number of another country's
        # range. The check before a purchase already asked for the number's own.
        # A failed answer counts only for a number that needs it.
        if e164 or not q.other_range:
            if isinstance(rules, BaseException):
                raise rules
            return rules
        async with _own_rules_slots():
            return await rules_asked(q.e164)

    def offer(
        q: NumberQuote, monthly_cents: int, asked: list[dict]
    ) -> CarrierOffer | None:
        # An empty answer is Telnyx saying the number has no ordering rules (US
        # and CA local, for example): the offer is ready. A non-empty answer
        # that names another country or type is unknown coverage, not an
        # exemption.
        matched = [
            r
            for r in asked
            if r.get("country_code") == country
            and r.get("phone_number_type") == kind
            and r.get("action") == "ordering"
        ]
        if asked and not matched:
            return None
        requirements = [r for rule in matched for r in rule["regulatory_requirements"]]
        subjects = sorted(subject_types_for(requirements))
        if company_only:
            # subject_types_for always allows a business.
            subjects = ["business"]
            # No rules would sell a company-only number to anyone: unknown, not
            # an exemption.
            if not requirements:
                return None
        needed = {r.get("id") for r in requirements}
        # A group can miss a rule this number has: then it does not count.
        valid = [
            a
            for a in approvals
            if a.subject_type in subjects
            and a.verification_id in approved
            and needed <= approved[a.verification_id]
        ]
        ready = not requirements or bool(valid)
        labels = [
            r.get("name") or r.get("field_type") or "Verification" for r in requirements
        ]
        if ready:
            friction = "none"
        elif any(r.get("field_type") == "document" for r in requirements):
            friction = "documents"
        elif all(r.get("field_type") in {"textual", "address"} for r in requirements):
            friction = "information"
        else:
            friction = "unknown"
        return CarrierOffer(
            provider="telnyx",
            e164=q.e164,
            country_code=country,
            number_type=kind,
            capabilities=sorted(set(q.capabilities) & set(capabilities) & routable),
            **monthly_price("telnyx", monthly_cents, capabilities),
            setup_cents=cents(q.upfront_cost),
            readiness="ready" if ready else "verification_required",
            regulatory_friction=friction,
            requirements=[] if ready else labels,
            subject_types=subjects if requirements else [],
            approvals=valid if requirements else [],
            locality=q.locality,
            region=q.region,
        )

    # A plain look (no count) keeps one offer. A skipped number falls to the
    # next, and a plain look of an org with an approved group goes on past a
    # number the group does not cover: the next one may be ready.
    wanted = count or 1
    seek_ready = count is None and bool(approved)
    results: list[CarrierOffer] = []
    while priced and (
        len(results) < wanted
        or (seek_ready and all(o.readiness != "ready" for o in results))
    ):
        size = max(wanted - len(results), 1)
        batch, priced = priced[:size], priced[size:]
        # Every lookup finishes before a failure is raised: none is left running.
        batch_rules = await asyncio.gather(
            *(rules_for(q) for q, _ in batch), return_exceptions=True
        )
        for (q, monthly_cents), asked in zip(batch, batch_rules):
            if isinstance(asked, BaseException):
                raise asked
            if found := offer(q, monthly_cents, asked):
                results.append(found)
    if seek_ready:
        # A stable sort: with none ready, the first number stays.
        results.sort(key=lambda o: o.readiness != "ready")
    return results[:wanted]


async def place_number_order(
    number_id: UUID, e164: str, verification_id: str | None, capabilities: list[str]
) -> str:
    """Order one exact number once; returns the Telnyx order id. Never retried."""
    order_number: dict[str, Any] = {"phone_number": e164}
    if verification_id:
        order_number["requirement_group_id"] = verification_id
    payload: dict[str, Any] = {
        "phone_numbers": [order_number],
        "customer_reference": str(number_id),
    }
    if "voice" in capabilities and settings.telnyx_connection_id:
        payload["connection_id"] = settings.telnyx_connection_id
    try:
        order = (await TelnyxClient().request("POST", "/number_orders", json=payload))[
            "data"
        ]
    except httpx.HTTPStatusError as exc:
        raise _order_rejection(exc) from None
    return order["id"]


# A reservation only adds to a hold Hail keeps itself, and a person waits for
# the answer: a slow one is given up.
_RESERVE_TIMEOUT = 6.0


def _reservation(body: dict) -> tuple[str, datetime]:
    """The reservation's id and its end. ``ValueError`` when Telnyx did not
    reserve the number."""
    data = body["data"]
    numbers = data.get("phone_numbers") or []
    if len(numbers) != 1 or numbers[0].get("status") != "success":
        raise ValueError("Telnyx did not reserve the number")
    return data["id"], datetime.fromisoformat(numbers[0]["expired_at"])


async def reserve_number(e164: str) -> tuple[str, datetime]:
    """Reserve one number for Hail's account (30 minutes). It stays in this
    account's searches, and an order takes it as usual. Telnyx has no way to
    end a reservation early, and refuses a second one for the same number:
    then the one this account still has is the answer.
    https://developers.telnyx.com/docs/numbers/phone-numbers/number-reservations
    """
    try:
        return _reservation(
            await TelnyxClient().request(
                "POST",
                "/number_reservations",
                json={"phone_numbers": [{"phone_number": e164}]},
                timeout=_RESERVE_TIMEOUT,
            )
        )
    except (httpx.HTTPStatusError, ValueError):
        if (kept := await _own_reservation(e164)) is None:
            raise
        return kept


async def _own_reservation(e164: str) -> tuple[str, datetime] | None:
    """The reservation of ``e164`` this account has now, the longest one."""
    body = await TelnyxClient().request(
        "GET",
        "/number_reservations",
        params={"filter[phone_numbers.phone_number]": e164},
        timeout=_RESERVE_TIMEOUT,
    )
    now = datetime.now(timezone.utc)
    found = [
        (r["id"], until)
        for r in body["data"]
        for n in r.get("phone_numbers") or []
        if n.get("phone_number") == e164
        and n.get("status") == "success"
        and (until := datetime.fromisoformat(n["expired_at"])) > now
    ]
    return max(found, key=lambda f: f[1], default=None)


async def extend_reservation(reservation_id: str) -> tuple[str, datetime]:
    """Add 30 minutes to the end of a reservation."""
    return _reservation(
        await TelnyxClient().request(
            "POST",
            f"/number_reservations/{path_id(reservation_id)}/actions/extend",
            timeout=_RESERVE_TIMEOUT,
        )
    )


def _order_rejection(exc: httpx.HTTPStatusError) -> CarrierRequestError:
    """The refusal with its codes, request id and reason (see
    ``CarrierRequestError.detail`` for who may read the reason)."""
    try:
        body = exc.response.json()
    except ValueError:
        body = None
    errors = body.get("errors") if isinstance(body, dict) else None
    codes = []
    reasons = []
    for error in errors[:10] if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        source = error.get("source")
        pointer = source.get("pointer") if isinstance(source, dict) else None
        said = [
            part
            for part in (error.get("title"), error.get("detail"), pointer)
            if isinstance(part, str) and part
        ]
        if said:
            reasons.append(": ".join(said))
        code = error.get("code")
        if (
            type(code) in (str, int)
            and re.fullmatch(r"[0-9]{1,10}", str(code))
            and str(code) not in codes
        ):
            codes.append(str(code))
    try:
        request_id = str(UUID(exc.response.headers.get("x-request-id", "")))
    except ValueError:
        request_id = None
    return CarrierRequestError(
        exc.response.status_code,
        codes=tuple(codes),
        request_id=request_id,
        # Not the usual shape: keep the body itself rather than no reason.
        detail="; ".join(reasons) or exc.response.text,
    )


async def telnyx_order_outcome(
    e164: str, number_id: UUID, order_id: str | None
) -> tuple[Literal["active", "failed", "pending", "missing"], str | None, str | None]:
    """Ask Telnyx what happened to an order. Holds no DB lock.

    Returns (state, owned resource id, Telnyx order id). ``missing`` means
    Telnyx has no record of the order; it is never treated as permission to
    submit another paid purchase.
    """
    api = TelnyxClient()
    if order_id:
        order = (await api.request("GET", f"/number_orders/{UUID(order_id)}"))["data"]
    else:
        # A crash/timeout after POST may lose the response. Recover by our
        # durable reference.
        result = await api.request(
            "GET",
            "/number_orders",
            params={
                "filter[customer_reference]": str(number_id),
                "page[size]": 100,
            },
        )
        matches = [
            o for o in result["data"] if o.get("customer_reference") == str(number_id)
        ]
        if not matches:
            return "missing", None, None
        if len(matches) > 1:
            return "pending", None, None
        order = matches[0]
    order_id = order.get("id") or order_id
    if order["status"] == "failure":
        return "failed", None, order_id
    # Only an explicit False keeps the order pending. A missing or null flag
    # is decided by the owned-number check below.
    if order["status"] != "success" or order.get("requirements_met") is False:
        return "pending", None, order_id
    owned = (
        await api.request(
            "GET",
            "/phone_numbers",
            params={"filter[phone_number]": e164.lstrip("+"), "page[size]": 100},
        )
    )["data"]
    match = next(
        (n for n in owned if n["phone_number"] == e164 and n.get("status") == "active"),
        None,
    )
    # Order-phone IDs and owned-phone IDs are distinct Telnyx resources.
    return (
        ("active", match["id"], order["id"])
        if match
        else ("pending", None, order["id"])
    )


async def release_telnyx_number(resource_id: str) -> None:
    """Release an owned Telnyx number. Raises ``CarrierNotConfigured`` if the
    API key is missing."""
    try:
        client = TelnyxClient()
    except ValueError as exc:
        raise CarrierNotConfigured(str(exc)) from exc
    await client.release_number(resource_id)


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
    return await telnyx_offers(
        org,
        country,
        kind,
        capabilities,
        get_http_client(),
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
    return await telnyx_stock(
        country,
        kind,
        capabilities,
        get_http_client(),
        city=city,
        region=region,
        count=count,
    )


async def place_order(number_id: UUID, offer: CarrierOffer) -> str:
    return await place_number_order(
        number_id, offer.e164, offer.verification_id, offer.capabilities
    )


async def order_outcome(
    e164: str, number_id: UUID, order_id: str | None, offer: CarrierOffer
) -> tuple[OrderState, str | None, str | None]:
    return await telnyx_order_outcome(e164, number_id, order_id)


async def release(resource_id: str) -> None:
    await release_telnyx_number(resource_id)


# --- inbound: a Telnyx number takes calls through the FQDN connection whose
# FQDN is LiveKit's SIP endpoint (docs/public/self-host/telnyx.md). Orders
# already set connection_id; this covers numbers bought before that and the
# detach on release.


def _connection_client() -> TelnyxClient:
    try:
        client = TelnyxClient()
    except ValueError as exc:
        raise CarrierNotConfigured(str(exc)) from exc
    if not settings.telnyx_connection_id:
        raise CarrierNotConfigured("TELNYX_CONNECTION_ID is not set")
    return client


async def _set_connection(resource_id: str | None, e164: str, connection: str) -> None:
    if not resource_id:
        raise CarrierNotConfigured(f"{e164} has no Telnyx phone number id")
    client = _connection_client()
    await client.request(
        "PATCH",
        f"/phone_numbers/{path_id(resource_id)}/voice",
        json={"connection_id": connection},
    )


async def attach_inbound_number(resource_id: str | None, e164: str) -> None:
    await _set_connection(resource_id, e164, settings.telnyx_connection_id)


async def detach_inbound_number(resource_id: str | None, e164: str) -> None:
    # The same connection carries outbound calls (set at purchase), so it stays.
    # The LiveKit inbound trunk number list is what gates inbound calls.
    return None


# --- call costs: each leg's SIP trunking detail record, found by its SIP
# Call-ID. Telnyx writes the record after the call ends.


async def leg_costs(legs: list[LegRef]) -> dict[UUID, LegCost]:
    try:
        client = TelnyxClient()
    except ValueError as exc:
        raise CarrierNotConfigured(str(exc)) from exc

    async def fetch(leg: LegRef) -> LegCost | None:
        body = await client.request(
            "GET",
            "/detail_records",
            params={
                "filter[record_type]": "sip-trunking",
                "filter[sip_call_id]": leg.sip_call_id,
                "filter[date_range]": "last_7_days",
            },
        )
        records = [r for r in body.get("data") or [] if r.get("cost") is not None]
        if not records:
            return None
        if any((r.get("currency") or "").upper() != "USD" for r in records):
            logger.warning("telnyx leg %s is not priced in USD", leg.sip_call_id)
            return None
        billed = [r for r in records if r.get("billed_sec") is not None]
        rate = records[0].get("rate")
        return LegCost(
            sum((Decimal(str(r["cost"])) for r in records), Decimal(0)),
            sum(int(r["billed_sec"]) for r in billed) if billed else None,
            Decimal(str(rate)) if rate is not None else None,
        )

    return await gather_leg_costs(
        "telnyx", [leg for leg in legs if leg.sip_call_id], fetch
    )
