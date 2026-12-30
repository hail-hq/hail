"""Fire-and-forget signed POST to the hail-website's internal endpoints.

Used by voicebot (and future SMS / email senders) to notify the website
that a billable usage event has been recorded, so the website's private
rater can turn it into a dollar debit row in near-real-time.

Self-host behavior: ``HAIL_BASE_URL`` is unset → notifier returns
immediately. ``usage_events`` rows accumulate locally as analytics; nobody
rates them.

HMAC: SHA-256 of the request body, sent as ``X-Hail-Signature: sha256=<hex>``.

Also hosts ``fetch_organization_name`` — the one request/response (not
fire-and-forget) call in this module: the API service resolves an org's
display name at call-creation time for the spoken TCPA disclosure, on a
tight budget, failing safe to ``None``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from decimal import Decimal
from typing import Any, NamedTuple

import aiohttp
from hailhq.core.config import settings
from hailhq.core.hmac_signing import sign
from hailhq.core.urls import join_url

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 5

# Org-name lookup budget. The lookup takes 0.5 to 1.0 s, so a 1 s budget
# timed out often and the AI line lost the business name. A failure still
# only degrades the line to generic wording.
_ORG_NAME_TIMEOUT_SECONDS = 2.0
# A name younger than this is used without asking hail.so again; an older one
# is refreshed, and kept when the refresh fails. The cache lives per process:
# it helps the API. Inbound calls run in a fresh voicebot process each, so
# they read the mirrored organizations table first (inbound_calls).
_ORG_NAME_TTL_SECONDS = 600.0
_org_names: dict[str, tuple[str, float]] = {}

_session: aiohttp.ClientSession | None = None
_pending_tasks: set[asyncio.Task[None]] = set()


def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS)
        )
    return _session


async def finish_pending() -> None:
    """Wait for the fire-and-forget requests still on their way. A process
    about to exit calls this, or they are lost with it."""
    if _pending_tasks:
        await asyncio.wait(set(_pending_tasks), timeout=_TIMEOUT_SECONDS)


async def aclose() -> None:
    """Drain in-flight notifier tasks, then close the module-level session.

    Wire into the service lifespan. Draining first matters: the
    fire-and-forget tasks in ``_pending_tasks`` are not tied to any
    request/response cycle, so they can still be mid-POST when the
    lifespan shuts down — closing the session under them would abort the
    send, and a task that had not yet touched the session would lazily
    create a fresh one that nothing ever closes.
    """
    global _session
    await finish_pending()
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


def _signed_body(payload: dict[str, Any]) -> tuple[bytes, dict[str, str]] | None:
    """Encode + sign a payload for the website's internal endpoints.

    Returns ``(body, headers)``, or ``None`` when ``HAIL_BASE_URL`` /
    ``HAIL_INTERNAL_SECRET`` are unset (self-host or unconfigured cloud) —
    the shared no-op guard for every caller in this module.
    """
    if not settings.hail_base_url or not settings.hail_internal_secret:
        return None
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Hail-Signature": sign(body, settings.hail_internal_secret),
    }
    return body, headers


async def _post(path: str, payload: dict[str, Any]) -> bool:
    """Send a signed POST to ``HAIL_BASE_URL``-relative ``path``.

    Errors are logged and swallowed: most callers are fire-and-forget. False
    then, so a caller that must get through can send it again.
    """
    parts = _signed_body(payload)
    if parts is None:
        return True  # self-host or unconfigured cloud; no-op
    body, headers = parts
    url = join_url(settings.hail_base_url, path)
    try:
        async with _get_session().post(url, data=body, headers=headers) as resp:
            if resp.status >= 400:
                text = await resp.text()
                logger.warning(
                    "[internal_webhook] %s returned %s: %s",
                    path,
                    resp.status,
                    text[:200],
                )
            return resp.status < 400
    except Exception:  # pragma: no cover — best-effort
        logger.warning("[internal_webhook] %s failed", path, exc_info=True)
        return False


async def fetch_organization_name(organization_id: str) -> str | None:
    """Resolve an organization's display name from hail-website.

    Fail-safe by design: unset config (self-host, same posture as the
    fire-and-forget notifier), timeout, non-200, connection error,
    malformed body, or a blank name all return the last name seen for the
    org, else ``None``. Never raises: the call-creation path must not be
    able to fail on this. Names are cached per process for
    ``_ORG_NAME_TTL_SECONDS``.
    """
    cached = _org_names.get(organization_id)
    if cached is not None and time.monotonic() - cached[1] < _ORG_NAME_TTL_SECONDS:
        return cached[0]
    name = await _lookup_organization_name(organization_id)
    if name is None:
        return cached[0] if cached is not None else None
    _org_names[organization_id] = (name, time.monotonic())
    return name


async def _lookup_organization_name(organization_id: str) -> str | None:
    parts = _signed_body({"organization_id": organization_id})
    if parts is None:
        return None
    body, headers = parts
    url = join_url(settings.hail_base_url, "api/internal/organizations/lookup")
    try:
        async with _get_session().post(
            url,
            data=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=_ORG_NAME_TIMEOUT_SECONDS),
        ) as resp:
            if resp.status != 200:
                logger.warning(
                    "[internal_webhook] org-name lookup returned %s", resp.status
                )
                return None
            payload = await resp.json()
    except Exception:
        logger.warning("[internal_webhook] org-name lookup failed", exc_info=True)
        return None
    name = payload.get("name") if isinstance(payload, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


# A cold read of the rate table on hail-website takes up to about 4 s.
_QUOTE_TIMEOUT_SECONDS = 5.0


def quotes_enabled() -> bool:
    """True when hail-website prices calls. Self-host: False, no caps."""
    return bool(settings.hail_base_url and settings.hail_internal_secret)


class CallQuote(NamedTuple):
    """A call's price from hail-website's private rater.

    ``plan_minutes_per_minute``: plan minutes one call minute uses (its
    legs' group weights, plus plan minutes for Other legs;
    0 when a plan pays none of it).
    ``plan_cents_per_minute``: the part of ``cents_per_minute`` those plan
    minutes pay (the whole price when the plan pays every part); any rest
    is paid from credits. Both 0 when the rater sends neither: the cap is the balance's
    alone (hailhq.core.call_allowance)."""

    cents_per_minute: Decimal
    cents_per_call: Decimal
    plan_minutes_per_minute: Decimal = Decimal(0)
    plan_cents_per_minute: Decimal = Decimal(0)
    # Plan minutes that pay ``cents_per_call`` (a per-call fee); 0 when the
    # plan never pays it (hailhq.core.call_allowance.fees_from_plan). It is
    # proportional to the fee, so it adds up across lines: a two-line
    # quote's share less the one-line share is the second line's.
    plan_minutes_per_call: Decimal = Decimal(0)


def _plan_fee_share(payload: dict, per_call: Decimal) -> Decimal:
    """The quote's optional ``plan_minutes_per_call``, or 0 when absent,
    out of range, or sent with no per-call fee."""
    try:
        minutes = Decimal(str(payload.get("plan_minutes_per_call") or 0))
    except Exception:
        minutes = Decimal(-1)
    if not minutes.is_finite() or minutes < 0 or (minutes > 0 and per_call <= 0):
        logger.warning("[internal_webhook] call quote plan fee ignored: %s", payload)
        return Decimal(0)
    return minutes


def _plan_share(payload: dict, per_minute: Decimal) -> tuple[Decimal, Decimal]:
    """The quote's optional plan fields, or (0, 0) when absent or out of
    range (a plan then pays nothing toward the cap)."""
    try:
        weight = Decimal(str(payload.get("plan_minutes_per_minute") or 0))
        share = Decimal(str(payload.get("plan_cents_per_minute") or 0))
    except Exception:
        weight = share = Decimal(-1)
    if (
        not weight.is_finite()
        or not share.is_finite()
        or weight < 0
        or share < 0
        or share > per_minute
        or (weight == 0) != (share == 0)
    ):
        if weight or share:
            logger.warning(
                "[internal_webhook] call quote plan share ignored: %s", payload
            )
        return Decimal(0), Decimal(0)
    return weight, share


async def quote_call_price(
    organization_id: str,
    legs: list[dict[str, str]],
    *,
    documents: bool = False,
) -> CallQuote | None:
    """What a call with these legs costs, from hail-website's private rater
    (``CallQuote``). Each leg is ``{direction, carrier, number_e164,
    caller_e164}``. ``documents``: an agent on the call answers from the
    workspace's documents (``hailhq.core.billing.CALL_META_DOCUMENTS``), sent
    as ``answers_from_documents``, which the rater prices higher. ``None``
    on any failure (unset config, timeout, non-200, bad body). Never
    raises."""
    payload: dict[str, Any] = {"organization_id": organization_id, "legs": legs}
    if documents:
        payload["answers_from_documents"] = True
    parts = _signed_body(payload)
    if parts is None:
        return None
    body, headers = parts
    url = join_url(settings.hail_base_url, "api/internal/voice-rates/quote")
    try:
        async with _get_session().post(
            url,
            data=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=_QUOTE_TIMEOUT_SECONDS),
        ) as resp:
            if resp.status != 200:
                logger.warning("[internal_webhook] call quote returned %s", resp.status)
                return None
            payload = await resp.json()
        per_minute = Decimal(str(payload["cents_per_minute"]))
        per_call = Decimal(str(payload.get("cents_per_call") or 0))
    except Exception:
        logger.warning("[internal_webhook] call quote failed", exc_info=True)
        return None
    if not per_minute.is_finite() or per_minute <= 0 or per_call < 0:
        logger.warning("[internal_webhook] call quote out of range: %s", payload)
        return None
    weight, share = _plan_share(payload, per_minute)
    return CallQuote(
        per_minute, per_call, weight, share, _plan_fee_share(payload, per_call)
    )


def _fire(path: str, payload: dict[str, Any]) -> None:
    """Schedule ``_post`` as a background task so callers don't pay HTTP RTT
    on their own commit path."""
    # Hold a reference so Python's GC doesn't drop the pending task —
    # ``asyncio.create_task`` only keeps a weak reference internally.
    task = asyncio.create_task(_post(path, payload))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


def notify_usage_event_recorded(usage_event_id: str) -> None:
    """Fire-and-forget kick to the website's rater.

    The rater is batch-aware on the receiving end; the ``usage_event_id``
    field is informational (for logs / debugging).
    """
    _fire("/api/internal/usage-events/rate", {"usage_event_id": usage_event_id})


def notify_sms_registration_changed(verification_id: str) -> None:
    """Fire-and-forget kick to the website's US texting fee rater. Call it
    after the commit that made the change (a filing saved, a campaign sent
    for review). The rater is idempotent and also sweeps on its own."""
    _fire("/api/internal/sms-registrations/rate", {"verification_id": verification_id})


async def rate_sms_registration(verification_id: str) -> None:
    """The same kick, awaited: returns once the rater answered, failed or
    timed out (``_TIMEOUT_SECONDS``). For a caller about to remove what the
    rater reads. The rater takes the organization's lock (``org_lock``):
    never await this while holding it."""
    await _post(
        "/api/internal/sms-registrations/rate", {"verification_id": verification_id}
    )


def notify_verification_decided(verification_id: str) -> None:
    """Fire-and-forget kick to the website, which emails the org's owners
    that a verification was approved or rejected. Call it after the commit
    that made the change. The website reads the row and skips one that is
    not approved or rejected."""
    _fire("/api/internal/verifications/decided", {"verification_id": verification_id})


def notify_verification_started(verification_id: str) -> None:
    """Fire-and-forget kick to the same route: a number registration that was
    on hold until it was paid is with the carrier now, so the website emails
    the owners and admins that the check started and what was set aside. Call
    it after the commit that made it 'submitted'. ``event`` tells it from a
    decision, also when the carrier decides before the website reads the row."""
    _fire(
        "/api/internal/verifications/decided",
        {"verification_id": verification_id, "event": "started"},
    )


async def tell_staff_of_address(verification_id: str) -> bool:
    """Ask the same route to email staff: papers are saved whose address they
    must settle. False when it did not get through: send it again later, as
    nobody else knows of these papers. Call it with no open transaction."""
    return await _post(
        "/api/internal/verifications/decided",
        {"verification_id": verification_id, "event": "address"},
    )


def notify_balance_debited(organization_id: str) -> None:
    """Fire-and-forget kick to the website after a debit written here (a
    number order's reservation, a verification's hold), so the website's
    auto top-up charges a workspace whose balance fell below its threshold
    at once. Call it after the commit. The website charges nothing for a
    workspace above its threshold, and also checks every workspace after
    each rating run, so a lost ping only delays the charge."""
    _fire("/api/internal/billing/auto-top-up", {"organization_id": organization_id})


def notify_number_ready(number_id: str) -> None:
    """Fire-and-forget kick to the website, which emails the org's owners
    that a bought number is active. Call it after the commit that made it
    active. The website reads the row and skips one that is not active."""
    _fire("/api/internal/numbers/ready", {"number_id": number_id})


def notify_number_top_up_reminder(quote_id: str, shortfall_cents: int) -> None:
    """Fire-and-forget kick to the website, which emails the org's owners
    that the number they tried to buy needs ``shortfall_cents`` more credits
    (0: the balance covers it now). Call it after the commit that stamped
    the quote's ``reminded_at``, so a reminder is sent at most once."""
    _fire(
        "/api/internal/numbers/top-up-reminder",
        {"quote_id": quote_id, "shortfall_cents": shortfall_cents},
    )


async def tollfree_verification_supported() -> bool:
    """Fail closed until the website's free TFV billing guards are deployed.

    A self-hosted install (no ``HAIL_BASE_URL``) has no Hail billing, so it
    always returns True.

    No cache: a rollback to an old rater must stop new filings immediately.
    Old websites lack the endpoint or marker. Neither permits a carrier write.
    """
    if not settings.hail_base_url:
        # Self-hosted install with no website: there is no Hail billing to
        # guard, for any organization on it.
        return True
    parts = _signed_body({})
    if parts is None:
        return False
    body, headers = parts
    try:
        async with _get_session().post(
            join_url(
                settings.hail_base_url, "api/internal/sms-registrations/capabilities"
            ),
            data=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS),
        ) as response:
            if response.status != 200:
                return False
            payload = await response.json()
    except Exception as exc:
        logger.warning(
            "[internal_webhook] TFV capability lookup failed: exception=%s",
            type(exc).__name__,
        )
        return False
    tf = payload.get("toll_free") if isinstance(payload, dict) else None
    return (
        isinstance(tf, dict)
        and tf.get("supported") is True
        and type(tf.get("filing_cents")) is int
        and tf["filing_cents"] == 0
        and type(tf.get("monthly_cents")) is int
        and tf["monthly_cents"] == 0
    )
