"""Twilio implementation of the carrier-side ``VoiceProvider`` interface.

The Twilio Python SDK is sync-only and uses ``requests`` for transport
under the hood. We wrap each individual SDK call in
``asyncio.to_thread`` so this adapter exposes ``async def`` methods to
FastAPI handlers without blocking the event loop. Tests mock at the
``requests`` boundary via ``responses`` so SDK API drift surfaces as
test failures rather than silent breakage.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from typing import TypeVar
from uuid import UUID

import requests
from hailhq.core.carrier_offer import (
    FILTERED_FETCH,
    Approval,
    CarrierOffer,
    cents,
    has_digits,
    number_prefix,
)
from hailhq.core.config import settings
from hailhq.core.providers.verification.twilio import _TWILIO_TO_SUBJECT
from hailhq.core.providers.voice.base import (
    CarrierNotConfigured,
    CarrierRequestError,
    LegCost,
    LegRef,
    NumberType,
    OrderState,
    ProviderCallStatus,
    VoiceProvider,
    gather_leg_costs,
)
from requests.adapters import HTTPAdapter
from twilio.base.exceptions import (
    TwilioException,
    TwilioRestException,
    TwilioServiceException,
)
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client as TwilioClient
from urllib3.exceptions import TimeoutError as ConnectionTimeout
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)


class TwilioVoiceProvider(VoiceProvider):
    """Carrier adapter for Twilio's REST API."""

    carrier = "twilio"

    def __init__(
        self,
        account_sid: str | None = None,
        auth_token: str | None = None,
        client: TwilioClient | None = None,
        timeout: float | None = None,
    ) -> None:
        self.account_sid = account_sid or settings.twilio_account_sid
        token = auth_token or settings.twilio_auth_token

        if client is None:
            if not self.account_sid or not token:
                raise ValueError(
                    "TwilioVoiceProvider requires twilio_account_sid + "
                    "twilio_auth_token (set them in settings or pass them "
                    "explicitly)."
                )
            client = TwilioClient(
                self.account_sid,
                token,
                http_client=(
                    TwilioHttpClient(timeout=timeout, max_retries=0)
                    if timeout is not None
                    else None
                ),
            )
        self._client = client

    async def release_number(self, provider_resource_id: str) -> None:
        try:
            await asyncio.to_thread(
                self._client.incoming_phone_numbers(provider_resource_id).delete
            )
        except TwilioRestException as exc:
            # Already gone at the carrier (released out of band, or a retry of
            # a half-completed release): the desired end state holds. Loud,
            # not silent — a 404 is also what wrong credentials (a different
            # (sub)account) or a stale/mangled SID produce, and in that case
            # the number is still live and billed at Twilio while we mark the
            # row released.
            if exc.status == 404:
                logger.warning(
                    "twilio release of %s returned 404; treating as already "
                    "released — if this number was expected to be live, check "
                    "the account credentials and the stored SID",
                    provider_resource_id,
                )
                return
            raise

    async def get_call_status(self, provider_call_sid: str) -> ProviderCallStatus:
        call = await asyncio.to_thread(self._client.calls(provider_call_sid).fetch)

        # Twilio's REST `Call` resource has no first-class "answered"
        # timestamp. `start_time` is when Twilio originated the call,
        # which is the closest signal available here. Real per-leg
        # answer events come in via webhooks (out of scope for this
        # adapter).
        answered_at = getattr(call, "start_time", None)
        ended_at = getattr(call, "end_time", None)
        raw_duration = getattr(call, "duration", None)
        duration_seconds = int(raw_duration) if raw_duration is not None else None

        return ProviderCallStatus(
            provider_call_sid=call.sid,
            status=call.status,
            answered_at=answered_at,
            ended_at=ended_at,
            duration_seconds=duration_seconds,
        )

    async def get_call_error_code(self, provider_call_sid: str) -> str | None:
        """Call errors live on Notifications, not the Call resource itself."""
        notifications = await asyncio.to_thread(
            self._client.calls(provider_call_sid).notifications.list, log=0, limit=20
        )
        codes = [str(n.error_code) for n in notifications if n.error_code]
        return next(
            (code for code in codes if code == "32205"), codes[0] if codes else None
        )

    async def hangup_call(self, provider_call_sid: str) -> None:
        await asyncio.to_thread(
            self._client.calls(provider_call_sid).update, status="completed"
        )


def _order_client() -> TwilioClient:
    """Short timeout, no retries: a paid purchase must never be repeated."""
    return TwilioClient(
        settings.twilio_account_sid,
        settings.twilio_auth_token,
        http_client=TwilioHttpClient(timeout=10, max_retries=0),
    )


# Number searches only read. They share their open connections: opening one
# can take longer than the answer itself.
_SEARCH_TIMEOUT_SECONDS = 6
# One exact number is the check before a purchase: it gets more time.
_EXACT_TIMEOUT_SECONDS = 10
# More than the searches of a few people at once, so nobody waits in line.
_SEARCHES_AT_ONCE = 32


class _RetryDropped(Retry):
    """Asks once more after a lost connection, never after a timeout: a
    second wait would double the time a search takes."""

    def increment(self, method=None, url=None, response=None, error=None, *args, **kw):
        retry = self.new(total=0) if isinstance(error, ConnectionTimeout) else self
        return super(_RetryDropped, retry).increment(
            method, url, response, error, *args, **kw
        )


_search_session = requests.Session()
_search_session.mount(
    "https://",
    HTTPAdapter(
        pool_maxsize=_SEARCHES_AT_ONCE,
        # Twilio can close an idle connection as it is used: ask once more.
        max_retries=_RetryDropped(total=1, status=0, redirect=0),
    ),
)
# Their own threads: one city typed starts a dozen requests, more than the
# shared pool of a small server holds.
_search_threads = ThreadPoolExecutor(
    max_workers=_SEARCHES_AT_ONCE, thread_name_prefix="twilio-search"
)
T = TypeVar("T")


def _search_client(timeout: float = _SEARCH_TIMEOUT_SECONDS) -> TwilioClient:
    """For reads only: orders use ``_order_client``, which never retries.
    Only the connections are shared. The SDK's http client keeps its last
    answer on itself, so one shared by two threads could mix them up."""
    http = TwilioHttpClient(pool_connections=False, timeout=timeout)
    http.session = _search_session
    return TwilioClient(
        settings.twilio_account_sid, settings.twilio_auth_token, http_client=http
    )


def _in_search_thread(work: Callable[[], T]) -> asyncio.Future[T]:
    """``asyncio.to_thread`` on the search threads (the trace goes along)."""
    context = contextvars.copy_context()
    return asyncio.get_running_loop().run_in_executor(
        _search_threads, context.run, work
    )


def _order_name(order_ref: UUID) -> str:
    return f"hail-order-{order_ref}"


def _service_refusal(exc: TwilioServiceException) -> CarrierRequestError:
    """The SDK copies these fields from the response body unchecked."""
    reasons = [exc.title, exc.detail]
    for error in exc.errors[:10] if isinstance(exc.errors, list) else []:
        if isinstance(error, dict):
            reasons += [error.get("detail"), error.get("pointer")]
    status = str(exc.status)
    return CarrierRequestError(
        # No usable status: the outcome is unknown, so the order is
        # reconciled and never refunded on a guess.
        int(status) if re.fullmatch(r"[45][0-9]{2}", status) else 502,
        codes=(str(exc.code),) if exc.code else (),
        detail=": ".join(str(r) for r in reasons if r) or None,
    )


async def purchase_ordered_number(
    e164: str, order_ref: UUID, bundle_sid: str | None, address_sid: str | None = None
) -> str:
    """Buy one exact number once; returns its SID. The friendly name lets
    ``find_ordered_number`` recover an outcome the response never delivered.
    ``address_sid``: the address of a number whose rules ask for one."""

    def create() -> str:
        kwargs = {"phone_number": e164, "friendly_name": _order_name(order_ref)}
        if bundle_sid:
            kwargs["bundle_sid"] = bundle_sid
        if address_sid:
            kwargs["address_sid"] = address_sid
        return _order_client().incoming_phone_numbers.create(**kwargs).sid

    try:
        return await asyncio.to_thread(create)
    except TwilioRestException as exc:
        raise CarrierRequestError(
            exc.status,
            codes=(str(exc.code),) if exc.code else (),
            detail=exc.msg,
        ) from None
    except TwilioServiceException as exc:
        # Twilio's newer error format (RFC 9457): not a TwilioRestException.
        raise _service_refusal(exc) from None


async def find_ordered_number(e164: str, order_ref: UUID) -> str | None:
    """SID of the number bought for ``order_ref``, or None if none was bought."""

    def lookup() -> str | None:
        found = _order_client().incoming_phone_numbers.list(phone_number=e164, limit=10)
        return next(
            (
                n.sid
                for n in found
                if n.phone_number == e164 and n.friendly_name == _order_name(order_ref)
            ),
            None,
        )

    return await asyncio.to_thread(lookup)


def _place_name(name: str | None) -> str | None:
    """Twilio names some places in capitals ("PHOENIX"); show them as the
    other carriers do ("Phoenix"). Mixed case stays as sent ("McAllen")."""
    if not name:
        return None
    return name.title() if name.isupper() else name


# Offers in a plain look, when the caller asks for no count.
_USUAL_OFFERS = 3

# Twilio prices a number type per country, the same for every number. The
# stock search keeps whether a type has a price it can sell at for this
# long, so it adds no request to most searches.
_PRICED_TTL_SECONDS = 600.0
# A failed price lookup is kept this long, so parallel stock checks do not
# each wait for Twilio again.
_PRICE_FAILED_TTL_SECONDS = 60.0
# (country, kind) -> (kept until, monthly cents, or the error when the
# lookup failed).
_priced: dict[tuple[str, str], tuple[float, int | BaseException]] = {}
# One price request at a time per (country, kind): parallel stock checks of
# one search share it, and other countries do not wait for it.
_priced_locks: dict[tuple[str, str], threading.Lock] = {}
_priced_locks_lock = threading.Lock()


class TwilioPriceUnavailable(Exception):
    """Twilio's price lookup failed recently: the stock is unknown."""


def _monthly_cents_sync(api: TwilioClient, country: str, kind: NumberType) -> int:
    """Twilio's monthly price for ``kind`` in ``country`` in US cents; 0 when
    it has none in US dollars (no offer can be sold then). The answer is
    kept for the stock search."""
    pricing = api.pricing.v1.phone_numbers.countries(country).fetch()
    prices = [
        p
        for p in (pricing.phone_number_prices or [])
        if p["number_type"].replace("-", "_").replace(" ", "_") == kind
    ]
    usd = (pricing.price_unit or "").upper() == "USD"
    monthly = max(cents(prices[0]["current_price"]), 0) if usd and prices else 0
    _priced[(country, kind)] = (time.monotonic() + _PRICED_TTL_SECONDS, monthly)
    return monthly


def _kept_price(country: str, kind: NumberType) -> int | None:
    """The kept price for ``kind`` in ``country`` (None when none is kept).
    Raises ``TwilioPriceUnavailable`` while a failed lookup is kept."""
    hit = _priced.get((country, kind))
    if hit is None or hit[0] <= time.monotonic():
        return None
    if isinstance(hit[1], BaseException):
        raise TwilioPriceUnavailable(f"{country} {kind}") from hit[1]
    return hit[1]


def _sellable_sync(api: TwilioClient, country: str, kind: NumberType) -> bool:
    """Whether ``kind`` in ``country`` has a price offers can use, kept for
    ``_PRICED_TTL_SECONDS``. When Twilio does not answer, this raises, so the
    stock search counts Twilio as unavailable and its answer is not kept;
    that failure is kept ``_PRICE_FAILED_TTL_SECONDS``. An answer it cannot
    read counts as no price, as ``offers`` sells nothing then either."""
    key = (country, kind)
    with _priced_locks_lock:
        lock = _priced_locks.setdefault(key, threading.Lock())
    with lock:
        kept = _kept_price(country, kind)
        if kept is not None:
            return kept > 0
        try:
            return _monthly_cents_sync(api, country, kind) > 0
        # requests' errors (timeouts, lost connections) are OSErrors.
        except (TwilioException, OSError) as exc:
            logger.warning(
                "Twilio price lookup failed: country=%s kind=%s", country, kind
            )
            _priced[key] = (time.monotonic() + _PRICE_FAILED_TTL_SECONDS, exc)
            raise
        except Exception:
            logger.warning(
                "Twilio price answer unreadable: country=%s kind=%s",
                country,
                kind,
                exc_info=True,
            )
            _priced[key] = (time.monotonic() + _PRICED_TTL_SECONDS, 0)
            return False


def _inventory_sync(
    api: TwilioClient,
    country: str,
    kind: NumberType,
    capabilities: list[str],
    e164: str | None = None,
    area_code: str | None = None,
    city: str | None = None,
    region: str | None = None,
    contains: str | None = None,
    ends_with: str | None = None,
    count: int | None = None,
) -> list:
    """Twilio's numbers for this search, with only the inventory request:
    no prices, no rules. Blocks; run it in a thread."""
    prefix = number_prefix(country, area_code) if area_code else None
    # One "contains" pattern per search: "+..." anchors the start, "...$" the
    # end and "%...%" matches anywhere; no wildcard may sit between digits,
    # so a start and an end never fit in one pattern. A digit search wins
    # the pattern; the area code then goes in AreaCode (US/CA only) or is
    # checked below.
    pattern = e164 or (
        f"{ends_with}$" if ends_with else f"%{contains}%" if contains else prefix
    )
    nanp_area = (
        {"area_code": area_code[:3]}
        if (contains or ends_with)
        and area_code
        and len(area_code) >= 3
        and country in ("US", "CA")
        else {}
    )
    inventory_api = getattr(api.available_phone_numbers(country), kind, None)
    if inventory_api is None:
        return []
    try:
        inventory = inventory_api.list(
            # A pattern may also match where it should not (mid-number,
            # or across the country code); a bigger page leaves enough
            # numbers after the checks below (DIDWW does the same).
            limit=(
                FILTERED_FETCH
                if prefix or contains or ends_with
                else count or _USUAL_OFFERS
            ),
            **{f"{c}_enabled": True for c in capabilities},
            **({"contains": pattern} if pattern else {}),
            **nanp_area,
            **({"in_locality": city} if city else {}),
            **({"in_region": region} if region else {}),
        )
    except TwilioRestException as exc:
        # Twilio answers 404 (20404) for a number type it does not sell in
        # this country. That is empty inventory, not a carrier outage.
        if exc.status == 404:
            return []
        raise
    except TwilioException as exc:
        # ``list()`` pages through ``Page.process_response``, which wraps a
        # non-200 page in a bare TwilioException with the response as the
        # second argument (not a TwilioRestException). Same 404 rule.
        response = exc.args[1] if len(exc.args) > 1 else None
        if getattr(response, "status_code", None) == 404:
            return []
        raise
    if e164:
        inventory = [n for n in inventory if n.phone_number == e164]
    if prefix:
        # "contains" may also match mid-number.
        inventory = [n for n in inventory if n.phone_number.startswith(prefix)]
    inventory = [
        n for n in inventory if has_digits(n.phone_number, contains, ends_with)
    ]
    if count:
        inventory = inventory[:count]
    return inventory


# Address SID -> its country, kept for the process: Twilio never changes the
# country of an address, so each is read once.
_address_countries: dict[str, str] = {}


def _asks_address(number) -> bool:
    return number.address_requirements not in (None, "none")


def _address_fits(rule: str, address_country: str | None, country: str) -> bool:
    """Whether an address in ``address_country`` meets a number's address
    rule, as Twilio names them: ``any`` (an address anywhere), ``local`` (in
    the number's country) or ``foreign`` (outside it). A rule not known here
    is met by no address."""
    if not address_country:
        return False
    here = address_country.upper() == country.upper()
    return (
        rule == "any" or (rule == "local" and here) or (rule == "foreign" and not here)
    )


def _region(number, country: str) -> str | None:
    # Twilio sometimes puts the country here ("US"), not a state.
    return number.region if number.region and number.region != country else None


async def twilio_stock(
    country: str,
    kind: NumberType,
    capabilities: list[str],
    city: str | None = None,
    region: str | None = None,
    count: int | None = None,
) -> list[str | None]:
    """The region of each number Twilio has for this search (None for a
    number with no region), from the inventory request, and none when the
    number type has no price ``offers`` can sell at (that answer is kept 10
    minutes). Raises when Twilio's price lookup fails, and at once
    (``TwilioPriceUnavailable``) while that failure is kept, a minute.
    ``offers`` can still drop a number for its rules."""
    if not settings.twilio_account_sid or not settings.twilio_auth_token:
        return []

    def search() -> list[str | None]:
        # A kept price failure: no inventory request, it would be dropped.
        _kept_price(country, kind)
        api = _search_client()
        inventory = _inventory_sync(
            api,
            country,
            kind,
            capabilities,
            city=city,
            region=region,
            count=count,
        )
        if not inventory or not _sellable_sync(api, country, kind):
            return []
        return [_region(n, country) for n in inventory]

    return await _in_search_thread(search)


async def twilio_offers(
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
    """Live Twilio inventory. ``approvals`` are the org's approved Hail
    verifications; one counts while its bundle is still approved at Twilio
    and was made for this country, type and the approval's subject type."""
    if not settings.twilio_account_sid or not settings.twilio_auth_token:
        return []
    if e164:
        city = None  # The exact number is enough (``discover_offers``).
    approvals = approvals or []

    timeout = _EXACT_TIMEOUT_SECONDS if e164 else _SEARCH_TIMEOUT_SECONDS

    # Three separate Twilio services, asked side by side: one after another
    # they take over a second. The price and the rules count only when there
    # are numbers.
    def find() -> list:
        return _inventory_sync(
            _search_client(timeout),
            country,
            kind,
            capabilities,
            e164=e164,
            area_code=area_code,
            city=city,
            region=region,
            contains=contains,
            ends_with=ends_with,
            count=count,
        )

    def price() -> int:
        # Quotes always ask for the live price: it is what the customer pays.
        return _monthly_cents_sync(_search_client(timeout), country, kind)

    def regulations() -> list:
        # Every end-user type: a person and a business each have their own
        # regulation. No hardcoded country exemptions.
        return _search_client(
            timeout
        ).numbers.v2.regulatory_compliance.regulations.list(
            iso_country=country,
            number_type=kind.replace("_", "-"),
            limit=100,
        )

    # The numbers first: when threads are short, the other two wait behind them
    # and can still be dropped.
    asked = [_in_search_thread(f) for f in (find, price, regulations)]
    for task in asked:
        # Read when it ends: with no numbers nobody else reads its error.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    try:
        inventory = await asked[0]
        if not inventory:
            return []
        monthly_cents = await asked[1]
        if monthly_cents <= 0:
            return []
        all_rules = await asked[2]
    finally:
        # Nobody needs what is left: a request still waiting for a thread is
        # dropped, so it does not hold up other searches.
        for task in asked:
            task.cancel()

    def discover() -> list[CarrierOffer]:
        api = _search_client(timeout)
        compliance = api.numbers.v2.regulatory_compliance
        # Some countries return a regulation resource with no required fields
        # (US local is one). Presence of a resource alone is not a bundle gate.
        if any(not isinstance(r.requirements, dict) for r in all_rules):
            raise ValueError("Twilio regulatory requirements unavailable")
        rules = [
            r
            for r in all_rules
            if any(r.requirements.values()) and r.end_user_type in _TWILIO_TO_SUBJECT
        ]
        # Regulation sid -> the subject type it is for.
        subject_of = {r.sid: _TWILIO_TO_SUBJECT[r.end_user_type] for r in rules}
        subject_types = sorted(set(subject_of.values()))
        valid: list[Approval] = []
        wanted = [a for a in approvals if a.subject_type in subject_types]
        if wanted:
            bundles = compliance.bundles.list(
                status="twilio-approved", friendly_name=f"hail-{org}", limit=100
            )
            approved = {
                b.sid: subject_of.get(b.regulation_sid)
                for b in bundles
                if b.friendly_name == f"hail-{org}"
            }
            valid = [
                a
                for a in wanted
                if a.verification_id
                and approved.get(a.verification_id) == a.subject_type
            ]
        # The country of each approval's address, read only when a number
        # asks for an address. One Twilio no longer has fits no number.
        address_country = _address_countries
        if any(_asks_address(n) for n in inventory):
            for sid in {a.address_id for a in valid if a.address_id}:
                if sid in address_country:
                    continue
                try:
                    address_country[sid] = api.addresses(sid).fetch().iso_country
                except (TwilioRestException, TwilioServiceException) as exc:
                    # Either error format (``purchase_ordered_number``); the
                    # newer one can carry its status as text.
                    if str(exc.status) != "404":
                        raise
        result = []
        for n in inventory:
            address_required = _asks_address(n)
            # The approvals that buy this number: with an address rule, only
            # those whose address meets it, and the purchase sends that address.
            if address_required:
                buys = [
                    a
                    for a in valid
                    if _address_fits(
                        n.address_requirements,
                        address_country.get(a.address_id),
                        country,
                    )
                ]
            else:
                buys = [a.model_copy(update={"address_id": None}) for a in valid]
            needs_documents = bool(
                rules
                and not valid
                and any(r.requirements.get("supporting_document") for r in rules)
            )
            labels = (
                [
                    (
                        "Supporting documents and regulatory bundle"
                        if needs_documents
                        else "Identity or business information verification"
                    )
                ]
                if rules and not valid
                else []
            )
            if address_required and not buys:
                labels.append("Verified address for this number")
            result.append(
                CarrierOffer(
                    provider="twilio",
                    e164=n.phone_number,
                    country_code=country,
                    number_type=kind,
                    capabilities=sorted(
                        k.lower()
                        for k, v in n.capabilities.items()
                        if v and k.lower() in {"voice", "sms"}
                    ),
                    monthly_cents=monthly_cents,
                    setup_cents=0,
                    readiness="verification_required" if labels else "ready",
                    regulatory_friction=(
                        "none"
                        if not labels
                        else "documents" if needs_documents else "information"
                    ),
                    requirements=labels,
                    subject_types=subject_types,
                    approvals=buys or valid,
                    locality=_place_name(n.locality),
                    region=_region(n, country),
                )
            )
        return result

    return await _in_search_thread(discover)


class LazyTwilioVoiceProvider(VoiceProvider):
    """Builds the Twilio client on first use, so a deployment without Twilio
    credentials can still serve numbers that belong to another carrier."""

    carrier = "twilio"

    def __init__(self) -> None:
        self._inner: TwilioVoiceProvider | None = None

    def _provider(self) -> TwilioVoiceProvider:
        if self._inner is None:
            self._inner = TwilioVoiceProvider()
        return self._inner

    async def release_number(self, provider_resource_id: str) -> None:
        await self._provider().release_number(provider_resource_id)

    async def get_call_status(self, provider_call_sid: str) -> ProviderCallStatus:
        return await self._provider().get_call_status(provider_call_sid)

    async def hangup_call(self, provider_call_sid: str) -> None:
        await self._provider().hangup_call(provider_call_sid)


# How long an answer about calls to a country holds, and how long a failed
# read waits before the next one.
_CALLS_ALLOWED_TTL_SECONDS = 600
_CALLS_ALLOWED_FAILED_TTL_SECONDS = 60
_CALLS_ALLOWED_TIMEOUT_SECONDS = 3
# Country → (monotonic time it expires, allowed).
_calls_allowed: dict[str, tuple[float, bool]] = {}


async def calls_allowed(country: str) -> bool:
    """Whether the account's voice geographic permissions let calls out to
    ``country`` (its ordinary numbers, not the high-risk ranges). An answer
    that cannot be read counts as yes: the dial itself then decides."""
    hit = _calls_allowed.get(country)
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]

    def read() -> bool:
        client = TwilioVoiceProvider(timeout=_CALLS_ALLOWED_TIMEOUT_SECONDS)._client
        found = client.voice.v1.dialing_permissions.countries(country).fetch()
        return found.low_risk_numbers_enabled is not False

    ttl = _CALLS_ALLOWED_TTL_SECONDS
    try:
        allowed = await asyncio.to_thread(read)
    except Exception as exc:
        logger.warning(
            "could not read whether calls to %s are allowed (%s)",
            country,
            type(exc).__name__,
        )
        allowed, ttl = True, _CALLS_ALLOWED_FAILED_TTL_SECONDS
    _calls_allowed[country] = (time.monotonic() + ttl, allowed)
    return allowed


async def release_twilio_number(resource_id: str) -> None:
    """Release an owned Twilio number. Raises ``CarrierNotConfigured`` if the
    credentials are missing."""
    try:
        provider = TwilioVoiceProvider()
    except ValueError as exc:
        raise CarrierNotConfigured(str(exc)) from exc
    await provider.release_number(resource_id)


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
    return await twilio_offers(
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
    return await twilio_stock(
        country, kind, capabilities, city=city, region=region, count=count
    )


async def place_order(number_id: UUID, offer: CarrierOffer) -> str:
    """Twilio buys at once: the result is the owned number's SID."""
    return await purchase_ordered_number(
        offer.e164, number_id, offer.verification_id, offer.address_id
    )


async def order_outcome(
    e164: str, number_id: UUID, order_id: str | None, offer: CarrierOffer
) -> tuple[OrderState, str | None, str | None]:
    sid = await find_ordered_number(e164, number_id)
    return ("active", sid, None) if sid else ("missing", None, None)


async def release(resource_id: str) -> None:
    await release_twilio_number(resource_id)


# --- inbound: attach the number to the Elastic SIP trunk whose origination
# URI is LiveKit (docs/public/self-host/twilio.md). Trunk membership is what
# makes Twilio send the INVITE to LiveKit; without it the number rings out.


def _trunk_sid() -> str:
    if not settings.twilio_sip_trunk_sid:
        raise CarrierNotConfigured("TWILIO_SIP_TRUNK_SID is not set")
    return settings.twilio_sip_trunk_sid


async def attach_inbound_number(resource_id: str | None, e164: str) -> None:
    """Idempotent: a number already on the trunk is left alone."""
    if not resource_id:
        raise CarrierNotConfigured(f"{e164} has no Twilio phone number SID")
    trunk_sid = _trunk_sid()

    def attach() -> None:
        trunk = _order_client().trunking.v1.trunks(trunk_sid)
        try:
            trunk.phone_numbers(resource_id).fetch()
            return  # already attached
        except TwilioRestException as exc:
            if exc.status != 404:
                raise
        trunk.phone_numbers.create(phone_number_sid=resource_id)

    try:
        await asyncio.to_thread(attach)
    except TwilioRestException as exc:
        raise CarrierRequestError(exc.status) from exc


async def detach_inbound_number(resource_id: str | None, e164: str) -> None:
    """Idempotent: a number not on the trunk (or already released) is fine."""
    if not resource_id:
        return
    trunk_sid = _trunk_sid()

    def detach() -> None:
        try:
            _order_client().trunking.v1.trunks(trunk_sid).phone_numbers(
                resource_id
            ).delete()
        except TwilioRestException as exc:
            if exc.status != 404:
                raise

    try:
        await asyncio.to_thread(detach)
    except TwilioRestException as exc:
        raise CarrierRequestError(exc.status) from exc


# --- origination URLs: where the Elastic SIP trunk sends calls (LiveKit).
# Only the operator script reads or changes them (scripts/ops/sip_trunks.py).


@dataclass(frozen=True)
class OriginationUrl:
    sid: str
    sip_url: str
    priority: int | None
    weight: int | None
    enabled: bool | None


async def origination_urls() -> list[OriginationUrl]:
    """The trunk's origination URLs, as Twilio lists them."""
    trunk_sid = _trunk_sid()

    def read() -> list[OriginationUrl]:
        return [
            OriginationUrl(u.sid, u.sip_url, u.priority, u.weight, u.enabled)
            for u in _order_client()
            .trunking.v1.trunks(trunk_sid)
            .origination_urls.list()
        ]

    try:
        return await asyncio.to_thread(read)
    except TwilioRestException as exc:
        raise CarrierRequestError(exc.status) from exc


async def set_origination_sip_url(sid: str, sip_url: str) -> None:
    """Change only the SIP URL: priority, weight and enabled stay as they are."""
    trunk_sid = _trunk_sid()

    def update() -> None:
        _order_client().trunking.v1.trunks(trunk_sid).origination_urls(sid).update(
            sip_url=sip_url
        )

    try:
        await asyncio.to_thread(update)
    except TwilioRestException as exc:
        raise CarrierRequestError(exc.status) from exc


# --- call costs: the price on each leg's Call resource. Twilio fills it in
# a few minutes after the call ends; until then it is null.


def _leg_cost(client: TwilioClient, sid: str) -> LegCost | None:
    try:
        call = client.calls(sid).fetch()
    except TwilioRestException as exc:
        if exc.status == 404:
            return None
        raise CarrierRequestError(exc.status) from exc
    if call.price is None:
        return None
    if (call.price_unit or "").upper() != "USD":
        logger.warning("twilio call %s is priced in %s, not USD", sid, call.price_unit)
        return None
    # Twilio reports a charge as a negative number. Its ``duration`` is talk
    # time, not the billed time, so billed_seconds stays unknown.
    return LegCost(abs(Decimal(call.price)))


async def leg_costs(legs: list[LegRef]) -> dict[UUID, LegCost]:
    """Twilio finds a leg by its CallSid only; a leg without one is skipped."""
    if not (settings.twilio_account_sid and settings.twilio_auth_token):
        raise CarrierNotConfigured("Twilio is not configured")
    client = _order_client()

    return await gather_leg_costs(
        "twilio",
        [leg for leg in legs if leg.carrier_call_id],
        lambda leg: asyncio.to_thread(_leg_cost, client, leg.carrier_call_id),
    )
