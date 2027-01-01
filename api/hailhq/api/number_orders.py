"""Durable, credit-reserved carrier orders. An ambiguous POST is never retried."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from hailhq.api import sms_registration
from hailhq.api.audit import write_audit_log
from hailhq.api.connected_numbers import ConnectedNumberError, give_way_unchecked_claim
from hailhq.api.deps import Principal
from hailhq.api.errors import unprocessable
from hailhq.api.funds import BILLING_URL
from hailhq.api.number_setup import (
    apply_setup,
    connect_named_agent,
    held_for,
    note_purchase_ended,
    still_buys,
    waiting_clause,
)
from hailhq.api.routes.verifications import approved_handles
from hailhq.core import sms_setup, telephony_catalog, verification_hold
from hailhq.core.billing import get_balance_cents, monthly_fee_ref
from hailhq.core.carrier_offer import Approval
from hailhq.core.carrier_routing import Outcome, carrier
from hailhq.core.db import org_lock, session_scope
from hailhq.core.internal_webhook import (
    notify_balance_debited,
    notify_number_ready,
    notify_number_top_up_reminder,
    notify_verification_decided,
)
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    AccountCredit,
    CarrierVerification,
    NumberOffer,
    OnboardingSetup,
    PhoneNumber,
)
from hailhq.core.number_holds import drop_hold, held_by_others, lock_number
from hailhq.core.number_offers import CarrierOffer, discover_offers
from hailhq.core.plans import (
    OVER_PLAN_REF_SUFFIX,
    PLAN_NUMBER_SOURCE,
    plan_number_cents,
)
from hailhq.core.providers.verification import get_verification_provider
from hailhq.core.providers.verification.rejections import customer_reason
from hailhq.core.providers.voice import (
    CarrierPreOrderError,
    CarrierRequestError,
    refusal_detail,
)
from hailhq.core.retention import org_closed, org_is_closed
from hailhq.core.schemas import NumberAcquireRequest
from sqlalchemy import and_, case, cast, delete, exists, or_, select, update
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# A running carrier check blocks other checks of the same order for this
# long. Longer than the slowest carrier check (4 calls of up to 40 s each),
# so two runs never both file a registration for one number.
ORDER_CHECK_LEASE = timedelta(minutes=5)
# A pending order is checked on every reconciler pass (about once a minute)
# this long after it was placed, until the carrier holds the number; after
# that, every ``slow_poll_interval`` if the carrier has one
# (hailhq.core.carrier_routing).
FAST_POLL_WINDOW = timedelta(hours=1)

# Quotes that expired unused are deleted after this long. Verification reads
# the carrier from a quote, and collecting documents can take hours.
QUOTE_RETENTION = timedelta(hours=24)
# Consumed quotes answer replays of the purchase that used them (idempotency
# keys live 24h) and are deleted after this long.
CONSUMED_QUOTE_RETENTION = timedelta(days=7)
# A stopped pending purchase stays listed with its reason this long.
STOPPED_PURCHASE_RETENTION = timedelta(days=30)
# A Buy click short of credits gets a reminder this long after, if the
# organization has bought no number since.
TOP_UP_REMINDER_DELAY = timedelta(hours=1)
# One organization gets at most one top-up reminder this often. The reminded
# quote is kept this long, so the purge does not forget it.
TOP_UP_REMINDER_GAP = timedelta(days=7)
_LONG_AGO = datetime.min.replace(tzinfo=timezone.utc)
# Text Postgres reads as a uuid: 32 hex digits, optional hyphens between
# groups of 4, in braces or not (both braces or neither).
_UUID_HEX = r"[0-9a-f]{4}(-?[0-9a-f]{4}){7}"
_UUID_TEXT = rf"^(\{{{_UUID_HEX}\}}|{_UUID_HEX})$"

NUMBER_TAKEN_DETAIL = "This number is already held or has a pending order"
# The number itself changed at the carrier (gone, no longer ready, a new
# price): a pending purchase skips it from then on.
OFFER_CHANGED_DETAIL = "Price, inventory or verification changed; refresh offers"
PURCHASE_STOPPED_DETAIL = "This purchase was cancelled or stopped"
PURCHASE_HELD_DETAIL = (
    "This quote is held for a number Hail buys once its verification is "
    "approved. Request a new quote, or cancel that purchase first."
)
PURCHASE_ENDED_DETAIL = (
    "The purchase that waited on this quote has ended. Request a new quote to "
    "buy a number."
)
# A pending purchase whose carrier orders failed this often stops as failed.
MAX_FAILED_ORDERS = 3
# A pending purchase waits this long after a refused or failed attempt
# before it searches the carrier again (hailhq.api.pending_purchases).
PENDING_RETRY_AFTER = timedelta(hours=1)
# Refusals in a row (one an hour) before a pending purchase stops.
MAX_REFUSALS = 24
NUMBER_SETUP_HELP_DETAIL = (
    "This number needs a little extra setup. "
    "Your credits are back in your balance. "
    "Email hi@hail.so and we will help you finish."
)


class RetryableError(HTTPException):
    """A refusal raised before any charge (503 unless said otherwise). The
    route does not cache it under the idempotency key, so a same-key retry
    can succeed."""

    def __init__(self, detail: str, status_code: int = 503) -> None:
        super().__init__(status_code=status_code, detail=detail)


def catalog_capabilities(
    country: str, kind: str, provider: str = "auto"
) -> dict[str, Any]:
    """422 unless the carrier's catalog (any carrier for 'auto') lists this
    country and number type."""
    caps = telephony_catalog.capabilities(country, kind, provider)
    if caps is None:
        raise unprocessable(
            f"we don't offer a {kind} number in {country} yet",
            loc=["body", "number_type"],
        )
    return caps


def _channel(number: PhoneNumber) -> str:
    return "voice" if "voice" in number.capabilities else "sms"


def plan_paid(number: PhoneNumber, ref: str) -> AccountCredit:
    """The ledger row of a monthly fee the plan pays (hailhq.core.plans):
    0 cents, one included number, the month's own fee ref."""
    return AccountCredit(
        organization_id=number.organization_id,
        kind="plan",
        channel=_channel(number),
        amount_cents=0,
        plan_units=1,
        qty=1,
        ref=ref,
        source=PLAN_NUMBER_SOURCE,
    )


def credit(number: PhoneNumber, amount: int, ref: str, source: str) -> AccountCredit:
    return AccountCredit(
        organization_id=number.organization_id,
        kind="credit" if amount > 0 else "debit",
        channel=_channel(number),
        amount_cents=amount,
        qty=1,
        ref=ref,
        source=source,
    )


async def finish_order(
    db: AsyncSession,
    number: PhoneNumber,
    *,
    resource_id: str | None,
    failed: bool = False,
    keep_setup: bool = False,
    reason: str | None = None,
    nothing_ordered: bool = False,
    number_gone: bool = True,
    stop_pending: bool = False,
):
    """Caller holds org lock. Move reservation to month fee, or refund once.

    ``reason`` is stored for a failed order and shown to the buyer; it is
    Hail's own wording, never the carrier's text (``rejected_registration``
    keeps that as ``carrier_reason`` in the metadata and on the
    verification).
    ``keep_setup`` charges the setup fee even on failure:
    the carrier already billed it and does not refund (the number was
    bought, then its registration was rejected or never cleared)."""
    if number.provisioning_state != "pending":
        return
    meta = dict(number.provisioning_metadata)
    offer = CarrierOffer.model_validate(meta["offer"])
    now = datetime.now(timezone.utc)
    if meta["billed"]:
        # The order reserved the total less what an included plan number
        # paid toward the first month then (hailhq.core.plans). What the plan
        # pays is decided again now: the order may finish later, after the
        # plan stopped, older numbers took the included ones, or the plan
        # paid another number this month (the balance can then dip by at
        # most the per-number cap).
        reserved = (
            offer.monthly_cents + offer.setup_cents - int(meta.get("plan_cents") or 0)
        )
        if reserved > 0:
            db.add(
                credit(
                    number,
                    reserved,
                    f"number_reservation_return:{number.id}",
                    "number_reservation",
                )
            )
        fee_ref = monthly_fee_ref(number.organization_id, number.id, now)
        plan_cents = (
            0
            if failed
            else await plan_number_cents(
                db, number.organization_id, offer.monthly_cents, number.id, now=now
            )
        )
        # What the plan paid in the end; "plan_cents" stays what the
        # reservation left out.
        meta["plan_cents_paid"] = plan_cents
        if plan_cents:
            db.add(plan_paid(number, fee_ref))
            if offer.monthly_cents > plan_cents:
                db.add(
                    credit(
                        number,
                        plan_cents - offer.monthly_cents,
                        f"{fee_ref}{OVER_PLAN_REF_SUFFIX}",
                        "monthly_fee",
                    )
                )
        elif not failed:
            db.add(credit(number, -offer.monthly_cents, fee_ref, "monthly_fee"))
        if offer.setup_cents and (not failed or keep_setup):
            db.add(
                credit(
                    number,
                    -offer.setup_cents,
                    f"number_setup:{number.id}",
                    "number_setup",
                )
            )
    number.provisioning_state = "failed" if failed else "active"
    if not failed:
        number.provider_resource_id = resource_id
        number.acquired_at = now
    meta["order_state"] = "failed" if failed else "complete"
    stopped_for = None
    if failed:
        meta["failure_reason"] = reason or "the carrier did not complete the order"
        stopped_for = await _end_pending_order(
            db, number, offer, nothing_ordered, number_gone, stop_pending
        )
    number.provisioning_metadata = meta
    if not failed or number_gone:
        # Kept when the order failed for another reason: the buyer can try
        # again in the time that is left.
        await drop_hold(db, number.organization_id, number.e164)
    await db.commit()
    if stopped_for is not None:
        # The approval email then names the next step (pick another number).
        notify_verification_decided(str(stopped_for))
    # The order's money is final: the website's auto top-up reads the real
    # balance (a failed order's reservation is back already).
    notify_balance_debited(str(number.organization_id))
    bought_for = (
        None
        if failed
        else await db.scalar(
            select(NumberOffer).where(
                NumberOffer.number_id == number.id,
                NumberOffer.buy_when_approved_at.is_not(None),
                # A stopped one bought later as a plain quote is not.
                NumberOffer.buy_stopped_at.is_(None),
            )
        )
    )
    if bought_for is not None:
        # Bought on approval: a setup that waited for it counts numbers from
        # this one. Bookkeeping only: a failure never skips the ready email
        # or the SMS setup below.
        # Read first: a rollback expires the row.
        number_id = number.id
        try:
            await note_purchase_ended(db, bought_for, number.created_at)
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("setup anchor for number %s failed", number_id)
            await db.refresh(number)
    if not failed and not await org_is_closed(db, number.organization_id):
        # The agent or call flow named for this number goes on it, else the setup chosen
        # at onboarding when this is the workspace's first new number, before
        # the email says the number is ready. Neither fails the order; the
        # background pass retries them. Read first: a rollback expires the row.
        number_id = number.id
        await connect_named_agent(db, number_id)
        await apply_setup(db, number_id)
        await db.refresh(number)
        # The website emails the owners that the number is theirs. A closed
        # org's number is released by the close step: no email.
        notify_number_ready(str(number.id))
    if (
        not failed
        and "sms" in number.capabilities
        # A closed org's number is released by the close step, not set up.
        and not await org_is_closed(db, number.organization_id)
    ):
        # The number is bought and billed; SMS setup is a separate, retried
        # step (assigning a texts agent or POST /enable-sms runs it again).
        # The commit above released the transaction-scoped org lock. Take it
        # again: two purchases must not both see "no service" and each
        # create one.
        try:
            await org_lock(db, number.organization_id)
            await db.refresh(number)
            await sms_setup.ensure_sms(db, number)
            await sms_registration.attach_if_registered(
                db, number, get_verification_provider
            )
            await db.commit()
        except sms_setup.SmsSetupError as exc:
            await db.rollback()
            logger.warning(
                "SMS setup deferred for %s after purchase: %s", number.e164, exc.stage
            )


async def _end_pending_order(
    db: AsyncSession,
    number: PhoneNumber,
    offer: CarrierOffer,
    nothing_ordered: bool,
    number_gone: bool = True,
    stop_now: bool = False,
) -> UUID | None:
    """A failed order Hail placed for a pending purchase
    (hailhq.api.pending_purchases). When the carrier surely ordered nothing
    (``nothing_ordered``: refused before or at the order), the purchase
    waits again and a later pass buys the closest number. Otherwise (the
    carrier's result is unknown, or it kept a setup fee) or after
    ``MAX_FAILED_ORDERS`` failed orders, it stops as ``failed``: a second
    order could leave Hail paying for two numbers. A refusal that is not
    about the number (``number_gone`` False: the carrier unreachable, a rate
    limit, Hail's own access) tries the same number again later, counted as
    a refusal (``MAX_REFUSALS``). A failed order the purchase goes on after is
    dismissed (``released_at``, as ``DELETE /numbers/{id}`` does): the
    workspace's list shows the waiting purchase, not each try. Returns the verification to email about a
    stop, else None."""
    row = await db.scalar(
        select(NumberOffer)
        .where(
            NumberOffer.number_id == number.id,
            NumberOffer.buy_when_approved_at.is_not(None),
            NumberOffer.buy_stopped_at.is_(None),
        )
        .with_for_update()
    )
    if row is None:
        return None
    now = datetime.now(timezone.utc)
    stored = row.offer or {}
    picked = stored.get("picked") or stored
    refusals = int(stored.get("refusals") or 0) + 1
    # ``stop_now``: Hail's own carrier account refused, no order each hour.
    # Its credit is back in the balance: kept for its next order, not for a
    # registration saved on hold (number_setup.short_purchases_cents).
    if not stop_now and nothing_ordered and not number_gone and refusals < MAX_REFUSALS:
        row.offer = {**stored, "picked": picked, "refusals": refusals, "short": True}
        row.number_id = None
        number.released_at = now
        row.expires_at = now + PENDING_RETRY_AFTER
        return None
    tries = int(stored.get("failed_orders") or 0) + 1
    if not stop_now and nothing_ordered and number_gone and tries < MAX_FAILED_ORDERS:
        row.offer = {
            **picked,
            "picked": picked,
            "failed_orders": tries,
            "refusals": stored.get("refusals", 0),
            # The next pass searches without the number that failed.
            "refused": [*stored.get("refused", []), number.e164],
            "short": True,
            # The days to top up go on (pending_purchases._usable_since).
            **{k: v for k, v in stored.items() if k == "usable_since"},
        }
        row.number_id = None
        number.released_at = now
        row.expires_at = now + PENDING_RETRY_AFTER
        return None
    row.buy_stopped_at = now
    row.buy_stopped_reason = "failed"
    row.short_of_funds_at = None
    await note_purchase_ended(db, row, now)
    if nothing_ordered:
        # Nothing at the carrier: asking again may order afresh. An order
        # whose result is unknown keeps its number id, so the quote never
        # orders a second number.
        row.number_id = None
    return offer.verification_row_id


# Shown to the buyer when the carrier refuses the end-user registration of a
# bought number and gives no reason.
REGISTRATION_REJECTED = (
    "the carrier rejected the end-user registration; "
    "start a new verification with corrected details"
)


async def give_back(number: PhoneNumber, resource_id: str) -> None:
    """Release a bought number the order will not keep. Never raises. When
    the carrier call fails, the resource id is kept on the row as
    ``unreleased_resource_id``: a failed order stores no resource id, and
    the number renews at the carrier until ``retry_unreleased_numbers`` gets
    it released. Saved by the caller's ``finish_order``."""
    try:
        await carrier(number.provider).release(resource_id)
    except Exception:
        logger.exception(
            "Could not release carrier number; will retry: number=%s resource=%s",
            number.id,
            resource_id,
        )
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "unreleased_resource_id": resource_id,
        }


async def rejected_registration(
    db: AsyncSession, number: PhoneNumber, resource_id: str | None
) -> str:
    """The carrier refused the end-user registration of a bought number.
    Releases the number, takes the approval back and marks the Hail
    verification rejected. The verification's ``rejection_reason`` quotes
    the carrier's text, if any, so the customer knows what to fix. The
    returned order reason is Hail's own wording only: it reaches the 409
    (which Logfire records) and the number's metadata. The carrier's text
    is also kept in the audit row's ``carrier_reason`` and the number's
    ``provisioning_metadata['carrier_reason']``. It is never logged: the log
    line names only the carrier and the org, number and verification ids.

    Caller holds the org lock and fails the order. The carrier calls run
    under that lock on purpose: two concurrent reconciles must never both
    see "pending" and both release the same number."""
    org = number.organization_id
    if resource_id:
        await give_back(number, resource_id)
    # Take the approval back, so the next quote asks for new papers
    # instead of filing the same rejected ones again.
    raw = None
    revoke = carrier(number.provider).revoke_registration
    if revoke is not None:
        try:
            raw = await revoke(
                CarrierOffer.model_validate(number.provisioning_metadata["offer"]), org
            )
        except Exception:
            logger.exception(
                "Could not revoke rejected carrier registration; take the "
                "approval back by hand: number=%s",
                number.id,
            )
    # DIDWW's reasons come from a fixed list plus a reviewer's note; Hail
    # has no fixes for them, so the customer reads the carrier's words.
    reason = customer_reason(
        [],
        [raw or ""],
        fallback=REGISTRATION_REJECTED,
        next_step="start a new verification",
    )
    verification = await _purchase_verification(db, number)
    # Not the carrier's text: a reviewer's note can quote the customer's
    # papers, and logs leave this server. It is kept in the DB below.
    logger.warning(
        "carrier %s rejected the registration of number %s (org %s, "
        "verification %s)",
        number.provider,
        number.id,
        org,
        verification.id if verification is not None else None,
    )
    if raw:
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "carrier_reason": raw,
        }
    if verification is not None:
        verification.state = "rejected"
        # Hail's wording plus the carrier's text; the carrier's text alone
        # is in the audit row below.
        verification.rejection_reason = reason
        verification.updated_at = datetime.now(timezone.utc)
        # Same audit trail as every other system-driven rejection
        # (see _reject_row in routes/verifications.py).
        await write_audit_log(
            org,
            None,
            "verification.reject",
            "carrier_verification",
            verification.id,
            {"rejected_by": None, "reason": reason, "carrier_reason": raw},
            actor_user_id=None,
            actor_kind="system",
        )
        if raw and raw.strip():
            # The order's failure_reason reaches the 409 (which Logfire
            # records) and the number's metadata: Hail's wording only. The
            # carrier's text stays on the verification.
            return f"{REGISTRATION_REJECTED}; the verification's rejection_reason says what to fix"
    return REGISTRATION_REJECTED


async def _purchase_verification(
    db: AsyncSession, number: PhoneNumber
) -> CarrierVerification | None:
    """The approved Hail verification the purchase of ``number`` used. The
    purchase stores its id in the offer; a number bought before that is
    matched by carrier, country and number type (oldest rule: one approved
    row per key)."""
    org = number.organization_id
    row_id = number.provisioning_metadata["offer"].get("verification_row_id")
    if row_id:
        row = await db.get(CarrierVerification, UUID(row_id))
        if row is None or row.organization_id != org or row.state != "approved":
            return None
        return row
    return (
        (
            await db.execute(
                select(CarrierVerification)
                .where(
                    CarrierVerification.organization_id == org,
                    CarrierVerification.provider == number.provider,
                    CarrierVerification.country_code == number.country_code,
                    CarrierVerification.number_type == number.number_type,
                    CarrierVerification.purpose == "number",
                    CarrierVerification.state == "approved",
                )
                .order_by(CarrierVerification.approved_at.desc())
            )
        )
        .scalars()
        .first()
    )


async def carrier_outcome(number: PhoneNumber) -> Outcome:
    """Ask the carrier what happened to this order. Holds no DB lock.

    Returns (state, owned resource id, carrier order id). ``missing`` means
    the carrier has no record of the order; it is never treated as
    permission to submit another paid purchase. ``rejected_registration``
    means the number exists but the end-user registration failed.
    """
    meta = number.provisioning_metadata
    return await carrier(number.provider).order_outcome(
        number.e164,
        number.id,
        meta.get("order_id"),
        CarrierOffer.model_validate(meta["offer"]),
    )


def _poll_interval(number: PhoneNumber, now: datetime) -> timedelta:
    """Wait between two checks of a pending order. Short at first, so an
    order the carrier finishes within minutes turns active on the next
    reconciler pass. The carrier's slow interval, if it has one, once the
    carrier holds the number (only a person's review of the registration is
    left; each check may file that registration) or after
    ``FAST_POLL_WINDOW`` (the order is stuck, and checking it every minute
    for days only loads the carrier and the logs)."""
    c = carrier(number.provider)
    if c.slow_poll_interval and (
        number.provisioning_metadata.get("carrier_holds_number")
        or now - number.created_at > FAST_POLL_WINDOW
    ):
        return c.slow_poll_interval
    return c.poll_interval


async def reconcile_order(
    db: AsyncSession, number: PhoneNumber, *, force: bool = False
):
    if number.provisioning_state != "pending":
        return
    org = number.organization_id
    timeout = carrier(number.provider).pending_timeout
    # Claim a poll under the org lock, then release it before carrier I/O.
    await org_lock(db, org)
    await db.refresh(number)
    if number.provisioning_state != "pending":
        await db.commit()
        return
    now = datetime.now(timezone.utc)
    poll_interval = _poll_interval(number, now)
    last_check = number.provisioning_metadata.get("last_checked_at")
    running = number.provisioning_metadata.get("check_started_at")
    if not force and (
        (last_check and now - datetime.fromisoformat(last_check) < poll_interval)
        or (running and now - datetime.fromisoformat(running) < ORDER_CHECK_LEASE)
    ):
        await db.commit()
        return
    number.provisioning_metadata = {
        **number.provisioning_metadata,
        "last_checked_at": now.isoformat(),
        "check_started_at": now.isoformat(),
    }
    await db.commit()
    lookup_error: Exception | None = None
    try:
        state, resource_id, order_id = await carrier_outcome(number)
    except Exception as exc:
        # Keep retrying until the timeout; after it, fail the order below.
        lookup_error = exc
        state, resource_id, order_id = "pending", None, None
    await org_lock(db, org)
    await db.refresh(number)
    if number.provisioning_state != "pending":
        await db.commit()
        return
    # The check answered: the next run may start.
    number.provisioning_metadata = {
        k: v for k, v in number.provisioning_metadata.items() if k != "check_started_at"
    }
    if lookup_error is not None and (
        datetime.now(timezone.utc) - number.created_at <= timeout
    ):
        await db.commit()
        raise lookup_error
    if order_id and number.provisioning_metadata.get("order_id") != order_id:
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "order_id": order_id,
        }
    if state == "pending" and resource_id:
        # The carrier holds the number: from now on the slow interval.
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "carrier_holds_number": True,
        }
    unfound = (
        state == "missing" and datetime.now(timezone.utc) - number.created_at > timeout
    )
    if state == "active":
        await finish_order(db, number, resource_id=resource_id)
    elif state == "failed":
        await finish_order(
            db,
            number,
            resource_id=None,
            failed=True,
            reason="the carrier reported the order as failed",
        )
    elif state == "rejected_registration":
        # The number exists at the carrier but the end-user registration was
        # refused. Stop its renewal and give the monthly fee back; the setup
        # fee stays (the carrier billed it and does not refund).
        # The carrier calls in here run under the org lock on purpose (see
        # rejected_registration).
        reason = await rejected_registration(db, number, resource_id)
        await finish_order(
            db,
            number,
            resource_id=None,
            failed=True,
            keep_setup=True,
            reason=reason,
        )
    elif (
        state == "pending" and datetime.now(timezone.utc) - number.created_at > timeout
    ):
        if lookup_error is not None:
            logger.error(
                "Carrier order lookups keep failing after timeout; failing it and "
                "refunding. Flagged for operator review (release the number at the "
                "carrier if the order later completed): number=%s carrier_order=%s",
                number.id,
                number.provisioning_metadata.get("order_id"),
                exc_info=lookup_error,
            )
        else:
            logger.warning(
                "Carrier order still pending after timeout; failing it and refunding: "
                "number=%s carrier_order=%s",
                number.id,
                number.provisioning_metadata.get("order_id"),
            )
        if resource_id:
            # The number was bought but its registration never cleared.
            # Release it; the setup fee stays (the carrier billed it and
            # does not refund).
            await give_back(number, resource_id)
            await finish_order(
                db,
                number,
                resource_id=None,
                failed=True,
                keep_setup=True,
                reason="the carrier did not approve the registration in time",
            )
        else:
            await finish_order(
                db,
                number,
                resource_id=None,
                failed=True,
                reason="the carrier did not confirm the order in time",
            )
    elif unfound:
        logger.error(
            "Carrier has no record of the order after timeout; failing it and "
            "refunding. Flagged for operator review (release the number at the "
            "carrier if it was bought): number=%s carrier_order=%s",
            number.id,
            number.provisioning_metadata.get("order_id"),
        )
        await finish_order(
            db,
            number,
            resource_id=None,
            failed=True,
            reason="the carrier has no record of the order",
        )
    await db.commit()


def _check_still_pending(row: NumberOffer, subject_type: str | None) -> None:
    """A 409 once a pending purchase was cancelled or stopped, or asked
    again for another buyer while this buy ran."""
    if (
        row.buy_when_approved_at is None
        or row.buy_stopped_at is not None
        or row.buy_subject_type != subject_type
    ):
        # Retryable: the pass neither counts it nor skips the number.
        raise RetryableError(PURCHASE_STOPPED_DETAIL, status_code=409)


async def note_short_of_funds(db: AsyncSession, row: NumberOffer) -> None:
    """Keep the first Buy click that was short of credits on the quote, for
    the top-up reminder (``remind_short_of_funds``). Commits: the 402 that
    follows ends the request."""
    if row.short_of_funds_at is None:
        row.short_of_funds_at = datetime.now(timezone.utc)
    await db.commit()


async def load_quote(db: AsyncSession, org: UUID, quote_id: UUID) -> NumberOffer:
    """Caller holds org lock. Locks the quote row and re-reads it from the DB."""
    row = (
        await db.execute(
            select(NumberOffer)
            .where(NumberOffer.id == quote_id, NumberOffer.organization_id == org)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Number quote not found")
    return row


async def _free_unchecked_claim(
    db: AsyncSession, org: UUID, quote_id: UUID, lk: LiveKitClient | None
) -> None:
    """Let an unchecked connected-number claim on the quoted number give way.
    Runs before the buyer's org lock: it may take the claim's org lock."""
    quote = await db.scalar(
        select(NumberOffer).where(
            NumberOffer.id == quote_id, NumberOffer.organization_id == org
        )
    )
    # Only a quote that can still buy frees a claim. The checks under the
    # org lock run again; these are the ones a failing request would fail.
    if (
        quote is None
        or quote.number_id is not None
        or quote.expires_at <= datetime.now(timezone.utc)
        or (quote.offer or {}).get("by_request")
        or not (quote.offer or {}).get("e164")
    ):
        return
    e164 = quote.offer["e164"]
    try:
        await give_way_unchecked_claim(db, lk, e164)
    except ConnectedNumberError as exc:
        if exc.code == "check_in_progress":
            # Temporary: the same idempotency key must work once the check ends.
            raise RetryableError(str(exc), status_code=409) from exc
        raise RetryableError(
            "The number could not be freed for this purchase; try again shortly"
        ) from exc


async def acquire_offer(
    db: AsyncSession,
    org: UUID,
    quote_id: UUID,
    *,
    country: str,
    kind: str | None,
    billed: bool,
    expected_total_cents: int | None = None,
    subject_type: str | None = None,
    verification_id: UUID | None = None,
    lk: LiveKitClient | None = None,
    pending: bool = False,
) -> PhoneNumber:
    """Buy the quoted number. ``pending``: the buy of a pending purchase
    (hailhq.api.pending_purchases), refused with a 409 once it was
    cancelled or stopped, also while the carrier lookup ran. ``kind`` is the
    number type the client sent, or
    None to take it from the quote; a different explicit type is a 422.
    ``verification_id`` and ``subject_type`` pick the approved verification
    to buy with (``pick_approval``). ``lk`` lets an unchecked connected-number
    claim on the quoted number give way first (without it, the claim keeps
    the number and the purchase is a 409)."""
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if pending:
        # Before the funds check: a cancelled purchase gets no top-up reminder.
        _check_still_pending(row, subject_type)
    elif (
        row.buy_when_approved_at is not None
        and row.number_id is None
        and (row.buy_stopped_at is None or (row.offer or {}).get("picked"))
    ):
        # Held for a pending purchase, or stopped with a nearby number a pass
        # wrote on it: never bought as the customer's own pick. A stopped one
        # holding the pick is a plain quote again.
        raise HTTPException(
            status_code=409,
            detail=(
                PURCHASE_HELD_DETAIL
                if row.buy_stopped_at is None
                else PURCHASE_ENDED_DETAIL
            ),
        )
    offer = CarrierOffer.model_validate(row.offer)
    if offer.by_request:
        # Support orders it by hand: no carrier order here, ever.
        raise unprocessable(
            "This number is set up by our team, not bought through the API. "
            "Ask support for it. Its quote_id still works for verification.",
            loc=["body", "quote_id"],
        )
    if offer.country_code != country or (
        kind is not None and offer.number_type != kind
    ):
        raise unprocessable(
            "Quote does not match the selected country or type",
            loc=["body", "quote_id"],
        )
    kind = offer.number_type
    if row.number_id:
        # Replay of a consumed quote charges nothing, so no price check.
        return await db.get(PhoneNumber, row.number_id)
    if (
        expected_total_cents is not None
        and expected_total_cents != offer.monthly_cents + offer.setup_cents
    ):
        # Refuse before any hold, charge or carrier call.
        raise HTTPException(
            status_code=409,
            detail=(
                "price differs from your expected total: the quote is "
                f"${(offer.monthly_cents + offer.setup_cents) / 100:.2f} "
                f"(${offer.monthly_cents / 100:.2f} monthly + "
                f"${offer.setup_cents / 100:.2f} setup); "
                "request a new quote"
            ),
        )
    # A quote made before Hail stopped selling this kind of number at this
    # carrier (telephony_catalog.not_sold): another carrier may still sell it,
    # so this says refresh, not "we don't offer".
    if telephony_catalog.not_sold(offer.provider, country, kind):
        raise HTTPException(
            status_code=409,
            detail="This offer is no longer available; refresh number offers",
        )
    catalog_capabilities(country, kind, offer.provider)
    if row.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(
            status_code=409, detail="Quote expired; refresh number offers"
        )
    if subject_type is not None and offer.subject_types:
        _check_subject_type(offer, subject_type)
    if verification_id is not None and offer.subject_types:
        await _check_verification_id(db, org, offer, verification_id, subject_type)
    if offer.readiness != "ready":
        raise unprocessable(
            "Complete this organization's regulatory verification first",
            loc=["body", "quote_id"],
        )
    approval = pick_approval(offer, subject_type, verification_id)
    total = offer.monthly_cents + offer.setup_cents

    async def short_of_funds() -> HTTPException | None:
        """A 402 when the balance plus the credit the chosen verification
        set aside (it pays for this purchase) is below what credits pay: the
        total, less what an included plan number pays toward the first
        month (hailhq.core.plans). A pending purchase with nothing to pay
        from credits is never short, also with a balance below zero: its
        verification was filed and approved on those terms."""
        held = (
            await verification_hold.open_hold_cents(db, org, approval.row_id)
            if approval is not None
            else 0
        )
        need = total - await plan_number_cents(db, org, offer.monthly_cents)
        short = need - (await get_balance_cents(db, org) + held)
        if short <= 0 or (pending and need <= 0):
            return None
        return HTTPException(
            status_code=402,
            detail=f"insufficient credits; add at least ${short / 100:.2f} (setup and the first month cost ${need / 100:.2f} from credits); top up at {BILLING_URL}",
        )

    # Cheap check first so an empty balance never costs a carrier round-trip.
    # Re-checked under the lock below, after the slow discovery.
    if billed and (no_funds := await short_of_funds()):
        await note_short_of_funds(db, row)
        raise no_funds
    # Hail's rows decide which approvals exist now; the carrier re-check
    # below only confirms they are still valid.
    approvals = (
        await approved_handles(
            db, get_verification_provider, org, country, kind, [offer.provider]
        )
        if offer.subject_types
        else {}
    )
    # Carrier discovery is slow: release the org lock and the quote row lock
    # first so other billing and number writes for this organization proceed.
    await db.commit()
    # Check both carrier price and regulatory readiness again before committing
    # money. The client cannot submit price, bundle ids, or a different number.
    # Only the quoted carrier can match, so only it is asked.
    live, unavailable = await discover_offers(
        org,
        country,
        kind,
        row.offer.get("requested_capabilities") or offer.capabilities,
        e164=offer.e164,
        city=offer.locality,
        providers=[offer.provider],
        approvals=approvals,
    )
    fresh = next(
        (o for o in live if o.provider == offer.provider and o.e164 == offer.e164), None
    )
    if fresh is None and offer.provider in unavailable:
        # The carrier lookup failed; that says nothing about the quote. The
        # route does not cache this response, so a retry can succeed.
        raise RetryableError("Carrier lookup unavailable; try again shortly")
    if (
        fresh is None
        or fresh.readiness != "ready"
        or (fresh.monthly_cents, fresh.setup_cents, fresh.subject_types)
        != (offer.monthly_cents, offer.setup_cents, offer.subject_types)
    ):
        raise HTTPException(status_code=409, detail=OFFER_CHANGED_DETAIL)
    if approval is not None and _ids(approval) not in map(_ids, fresh.approvals):
        # The approval, not the number: the number may still be bought.
        raise HTTPException(
            status_code=409,
            detail="Verification changed; refresh offers",
        )
    # The purchase uses the chosen approval's carrier ids, and the number
    # remembers which verification it used.
    offer.subject_type = approval.subject_type if approval else None
    offer.subject_name = approval.subject_name if approval else None
    offer.verification_row_id = approval.row_id if approval else None
    offer.verification_id = approval.verification_id if approval else None
    offer.address_id = approval.address_id if approval else None
    # Every check before the order has passed (quote, price, readiness,
    # funds): only now may an unchecked connected-number claim give way. The
    # carrier can still refuse the order after this; the claim stays released.
    # A number on hold elsewhere is refused below: its claim stays.
    if await held_by_others(db, org, [offer.e164]):
        raise RetryableError(NUMBER_TAKEN_DETAIL, status_code=409)
    # No lock is held here, and this runs before the buyer's org lock.
    await _free_unchecked_claim(db, org, quote_id, lk)
    await org_lock(db, org)
    await lock_number(db, offer.e164)
    row = await load_quote(db, org, quote_id)
    if row.number_id:
        # A concurrent request consumed this quote while we were checking.
        return await db.get(PhoneNumber, row.number_id)
    if pending:
        _check_still_pending(row, subject_type)
        if approval is not None and not await still_buys(db, row, approval.row_id):
            # Papers were sent for this very number meanwhile: they name who
            # it is registered to. The next pass waits for them.
            raise RetryableError(PURCHASE_STOPPED_DETAIL, status_code=409)
    if billed and (no_funds := await short_of_funds()):
        await note_short_of_funds(db, row)
        raise no_funds
    existing = (
        await db.execute(
            select(PhoneNumber.id)
            .where(
                PhoneNumber.e164 == offer.e164,
                PhoneNumber.provisioning_state.not_in(("released", "failed")),
            )
            .limit(1)
        )
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail=NUMBER_TAKEN_DETAIL)
    if await held_by_others(db, org, [offer.e164]):
        # Only for a few minutes: the same request can work after that, and a
        # pending purchase does not skip the number.
        raise RetryableError(NUMBER_TAKEN_DETAIL, status_code=409)
    if approval is not None:
        # The verification's hold goes back in the same commit as the
        # order's own hold below: the order now holds the money. If the
        # order fails, its refund goes to the balance; this hold is not made
        # again. Before the number is added: this read flushes the session.
        await verification_hold.release_hold(db, org, approval.row_id)
    number = PhoneNumber(
        id=uuid4(),
        organization_id=org,
        e164=offer.e164,
        country_code=country,
        number_type=kind,
        capabilities=offer.capabilities,
        provider=offer.provider,
        provisioning_state="pending",
        is_pool=False,
        provisioning_metadata={
            "offer": offer.model_dump(mode="json"),
            "billed": billed,
            "monthly_cents": offer.monthly_cents,
            "monthly_price_version": offer.monthly_price_version,
            "base_monthly_cents": offer.base_monthly_cents,
            "capability_monthly_cents": offer.capability_monthly_cents,
            "currency": "USD",
            "order_state": "submitting",
        },
    )
    if billed and (plan_cents := await plan_number_cents(db, org, offer.monthly_cents)):
        # An included plan number: the plan pays (part of) its first month,
        # so the order reserves only the rest (hailhq.core.plans).
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "plan_cents": plan_cents,
        }
    db.add(number)
    row.number_id = number.id
    reserved = total - int(number.provisioning_metadata.get("plan_cents") or 0)
    if billed and reserved > 0:
        db.add(
            credit(
                number,
                -reserved,
                f"number_reservation:{number.id}",
                "number_reservation",
            )
        )
    # Persist BEFORE the non-transactional carrier operation. A retry sees this
    # consumed quote and pending number even if the process dies mid-request.
    try:
        await db.commit()
    except IntegrityError:
        # The unique index is global; the org lock is not. Another organization
        # won the same number. Nothing was charged or ordered.
        await db.rollback()
        raise HTTPException(status_code=409, detail=NUMBER_TAKEN_DETAIL) from None
    # Held through the carrier call on purpose: finish_order and the metadata
    # write below act on this in-memory row and must not interleave with
    # reconcile_order. The cost is that same-organization writes wait for the
    # carrier (its HTTP timeout, 10 to 20 s).
    await org_lock(db, org)
    try:
        placed = await carrier(offer.provider).place_order(number.id, offer)
        if carrier(offer.provider).async_orders:
            number.provisioning_metadata = {
                **number.provisioning_metadata,
                "order_id": placed,
                "order_state": "pending",
            }
            await drop_hold(db, org, offer.e164)
            await db.commit()
            # The carrier took the order: its reservation stands.
            notify_balance_debited(str(org))
        else:
            await finish_order(db, number, resource_id=placed)
    except CarrierPreOrderError as exc:
        # No order was sent to the carrier: nothing to reconcile.
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "carrier_error": {"status": exc.status, "detail": exc.detail},
        }
        await finish_order(
            db,
            number,
            resource_id=None,
            failed=True,
            reason=(
                "the number is no longer available"
                if exc.status == 410
                else "the carrier could not be reached; nothing was ordered"
            ),
            nothing_ordered=True,
            number_gone=exc.status == 410,
        )
    except (httpx.HTTPStatusError, CarrierRequestError) as exc:
        status = (
            exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError)
            else exc.status
        )
        codes = list(exc.codes) if isinstance(exc, CarrierRequestError) else []
        request_id = exc.request_id if isinstance(exc, CarrierRequestError) else None
        detail = (
            exc.detail
            if isinstance(exc, CarrierRequestError)
            else refusal_detail(exc.response.text)
        )
        number.provisioning_metadata = {
            **number.provisioning_metadata,
            "carrier_error": {
                "status": status,
                "codes": codes,
                "request_id": request_id,
                # The carrier's reason, for support only: it can name the
                # applicant, so it is not logged or returned by the API.
                "detail": detail,
            },
        }
        if 400 <= status < 500 and status not in (408, 409):
            restricted = number.provider == "telnyx" and "20003" in codes
            number.provisioning_metadata = {
                **number.provisioning_metadata,
                "failure_code": (
                    "carrier_account_restricted"
                    if restricted
                    else "carrier_order_rejected"
                ),
            }
            logger.warning(
                "Carrier rejected number order: provider=%s organization=%s number=%s "
                "status=%s codes=%s request_id=%s",
                number.provider,
                org,
                number.id,
                status,
                codes,
                request_id,
            )
            await finish_order(
                db,
                number,
                resource_id=None,
                failed=True,
                reason=(
                    NUMBER_SETUP_HELP_DETAIL
                    if restricted
                    else f"the carrier rejected the order (HTTP {status})"
                ),
                # A 4xx refusal places no order (408 and 409 are not here).
                nothing_ordered=True,
                # Hail's own account refused (restricted, 401, 403): a pending
                # purchase stops at once, no order each hour.
                stop_pending=restricted or status in (401, 403),
                # A rate limit is not about the number: the same one later.
                number_gone=status != 429,
            )
        else:
            # Unknown outcome: keep the reservation for reconciliation.
            await db.commit()
            logger.warning(
                "Carrier order outcome unknown: number=%s status=%s codes=%s request_id=%s",
                number.id,
                status,
                codes,
                request_id,
            )
    except Exception:
        # Do not expose provider payloads or retry this order on another carrier.
        await db.rollback()
        await db.refresh(number)
        logger.warning(
            "Carrier order requires reconciliation: number=%s",
            number.id,
            exc_info=True,
        )
    # Status reads can fail after a successful POST. They must never enter the
    # submission rejection/refund handler above.
    if (
        carrier(number.provider).async_orders
        and number.provisioning_state == "pending"
        and number.provisioning_metadata.get("order_id")
    ):
        try:
            await reconcile_order(db, number)
        except Exception:
            await db.rollback()
            await db.refresh(number)
            logger.warning(
                "Carrier order status unavailable: number=%s", number.id, exc_info=True
            )
    return number


_WHO = {"person": "a person", "business": "a company"}


def _check_subject_type(offer: CarrierOffer, subject_type: str) -> None:
    """422 when the number does not take this subject type, or the org has
    no approved verification of it that the carrier still accepts."""
    who = _WHO[subject_type]
    if subject_type not in offer.subject_types:
        raise unprocessable(
            f"This number cannot be bought with a verification as {who}.",
            loc=["body", "subject_type"],
        )
    if not any(a.subject_type == subject_type for a in offer.approvals):
        raise unprocessable(
            f"Verify as {who} first",
            loc=["body", "subject_type"],
        )


async def _check_verification_id(
    db: AsyncSession,
    org: UUID,
    offer: CarrierOffer,
    verification_id: UUID,
    subject_type: str | None,
) -> None:
    """422 on ``verification_id`` unless it is one of this org's approved
    number verifications that the carrier still accepts for this offer, of
    ``subject_type`` when one was passed."""
    row = await db.get(CarrierVerification, verification_id)
    if (
        row is None
        or row.organization_id != org
        or row.purpose != "number"
        or (row.provider, row.country_code, row.number_type)
        != (offer.provider, offer.country_code, offer.number_type)
    ):
        raise unprocessable(
            "This verification is not one of yours for this number. "
            "Pass an id from the quote's verifications.",
            loc=["body", "verification_id"],
        )
    if row.state != "approved":
        raise unprocessable(
            "This verification is not approved yet.",
            loc=["body", "verification_id"],
        )
    if subject_type is not None and row.subject_type != subject_type:
        raise unprocessable(
            f"This verification is not as {_WHO[subject_type]}.",
            loc=["body", "verification_id"],
        )
    if all(a.row_id != verification_id for a in offer.approvals):
        raise unprocessable(
            "This verification cannot be used for this number. "
            "Request new quotes and pick one of its verifications.",
            loc=["body", "verification_id"],
        )


def _ids(a: Approval) -> tuple:
    """What must not change between quote and purchase: the Hail row and
    the carrier ids the order passes."""
    return (a.row_id, a.verification_id, a.address_id)


def pick_approval(
    offer: CarrierOffer, subject_type: str | None, verification_id: UUID | None
) -> Approval | None:
    """The approved verification this purchase uses, or None when the number
    needs none. ``verification_id`` names it (already checked); else the
    one approval left after the ``subject_type`` filter is used, and more
    than one is a 422."""
    if not offer.subject_types:
        return None  # No verification needed: both are ignored.
    if verification_id is not None:
        return next(a for a in offer.approvals if a.row_id == verification_id)
    left = [
        a
        for a in offer.approvals
        if a.subject_type in offer.subject_types
        and (subject_type is None or a.subject_type == subject_type)
    ]
    if len(left) > 1:
        raise unprocessable(
            "You have more than one verification for this number. "
            "Pass verification_id.",
            loc=["body", "verification_id"],
        )
    return left[0] if left else None


async def purchase_number(
    db: AsyncSession,
    principal: Principal,
    body: NumberAcquireRequest,
    lk: LiveKitClient | None = None,
) -> PhoneNumber:
    """The one purchase entry point for POST /numbers: it buys a quote.

    Raises HTTPException for every rejection; the caller caches it under the
    idempotency key unless it is a RetryableError.
    """
    number = await acquire_offer(
        db,
        principal.organization_id,
        body.quote_id,
        country=body.country_code,
        # An omitted type comes from the quote; only an explicit one can conflict.
        kind=body.number_type if "number_type" in body.model_fields_set else None,
        billed=principal.auth_kind != "shared",
        expected_total_cents=body.expected_total_cents,
        subject_type=body.subject_type,
        verification_id=body.verification_id,
        lk=lk,
    )
    if number.provisioning_state == "failed":
        # The hold was refunded; nothing is owed. Say so instead of a 201.
        reason = number.provisioning_metadata.get(
            "failure_reason", "the carrier did not complete the order"
        )
        raise HTTPException(
            status_code=409,
            detail=(
                NUMBER_SETUP_HELP_DETAIL
                if number.provisioning_metadata.get("failure_code")
                == "carrier_account_restricted"
                else f"Number order failed and credits were refunded: {reason}"
            ),
        )
    if number.provisioning_state == "released":
        # A replayed quote whose number was released since. It is not a new purchase.
        raise HTTPException(
            status_code=409,
            detail="The number bought with this quote was released; request a new quote",
        )
    return number


async def reconcile_pending_orders():
    """Fresh session per number: one carrier/DB failure cannot stall the batch."""

    async with session_scope() as db:
        ids = (
            (
                await db.execute(
                    select(PhoneNumber.id)
                    .where(
                        PhoneNumber.provisioning_state == "pending",
                        PhoneNumber.provisioning_metadata.has_key("offer"),
                    )
                    .order_by(PhoneNumber.updated_at)
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
    for number_id in ids:
        try:
            async with session_scope() as db:
                number = await db.get(PhoneNumber, number_id)
                if number:
                    await reconcile_order(db, number)
                    number.updated_at = datetime.now(timezone.utc)
                    await db.commit()
        except Exception:
            logger.warning(
                "Number order reconciliation failed: number=%s; will retry",
                number_id,
                exc_info=True,
            )


async def retry_release(db: AsyncSession, number: PhoneNumber) -> None:
    """Release a number whose release failed when its order was failed.
    Carrier errors propagate and the id stays for the next try. The carrier
    call runs under the org lock, like the first release, so two runs
    never act on the same row."""
    await org_lock(db, number.organization_id)
    await db.refresh(number)
    resource_id = number.provisioning_metadata.get("unreleased_resource_id")
    if resource_id:
        await carrier(number.provider).release(resource_id)
        number.provisioning_metadata = {
            k: v
            for k, v in number.provisioning_metadata.items()
            if k != "unreleased_resource_id"
        }
    await db.commit()


async def retry_unreleased_numbers():
    """Fresh session per number, like ``reconcile_pending_orders``. Oldest
    ``updated_at`` first; a row that failed again goes to the back."""
    async with session_scope() as db:
        ids = (
            (
                await db.execute(
                    select(PhoneNumber.id)
                    .where(
                        PhoneNumber.provisioning_metadata.has_key(
                            "unreleased_resource_id"
                        )
                    )
                    .order_by(PhoneNumber.updated_at)
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
    for number_id in ids:
        try:
            async with session_scope() as db:
                number = await db.get(PhoneNumber, number_id)
                if number:
                    await retry_release(db, number)
        except Exception:
            logger.warning(
                "Carrier release retry failed: number=%s; will retry",
                number_id,
                exc_info=True,
            )
            # Move the row to the back, so rows beyond the limit get a turn.
            async with session_scope() as db:
                await db.execute(
                    update(PhoneNumber)
                    .where(PhoneNumber.id == number_id)
                    .values(updated_at=datetime.now(timezone.utc))
                )
                await db.commit()


async def purge_expired_quotes() -> int:
    """Delete stale quotes: unused ones after QUOTE_RETENTION, consumed ones
    after CONSUMED_QUOTE_RETENTION. Returns how many. A quote a number
    registration kept for a resubmit stays while its answers are kept (30
    days after submit at most): the resubmit and the console's form read the
    carrier and the credit to set aside from it. A purchase waiting for an
    approval keeps its quote too, and a stopped one STOPPED_PURCHASE_RETENTION
    after it stopped."""
    now = datetime.now(timezone.utc)
    async with session_scope() as db:
        # One uncorrelated subquery: Postgres reads the kept quotes once,
        # and the ids compare as uuids (any spelling Postgres reads as one).
        # A value that is not a UUID is skipped, never fails the purge.
        quote_id = CarrierVerification.provider_refs["application"]["quote_id"].astext
        is_uuid = quote_id.op("~*")(_UUID_TEXT)
        kept = select(cast(case((is_uuid, quote_id)), PG_UUID(as_uuid=True))).where(
            CarrierVerification.purpose == "number", is_uuid
        )
        result = await db.execute(
            delete(NumberOffer).where(
                NumberOffer.id.notin_(kept),
                # A purchase waiting for an approval keeps its quote
                # (hailhq.api.pending_purchases) until it is bought or ends,
                # and a stopped one stays listed with its reason for a while.
                ~(
                    NumberOffer.buy_when_approved_at.is_not(None)
                    & NumberOffer.buy_stopped_at.is_(None)
                    & NumberOffer.number_id.is_(None)
                ),
                # A bought one stays while its order is pending, while its
                # agent or call flow is not on the number yet, or while the workspace's
                # onboarding setup waits: the setup finds that number
                # through it (hailhq.api.number_setup).
                ~(
                    NumberOffer.buy_when_approved_at.is_not(None)
                    & NumberOffer.buy_stopped_at.is_(None)
                    & NumberOffer.number_id.is_not(None)
                    & (
                        NumberOffer.buy_connect_agent_id.is_not(None)
                        | NumberOffer.buy_call_flow.is_not(None)
                        | exists().where(
                            PhoneNumber.id == NumberOffer.number_id,
                            PhoneNumber.provisioning_state == "pending",
                        )
                        | exists().where(
                            OnboardingSetup.organization_id
                            == NumberOffer.organization_id,
                            OnboardingSetup.applied_at.is_(None),
                        )
                    )
                ),
                or_(
                    NumberOffer.buy_stopped_at.is_(None),
                    NumberOffer.buy_stopped_at < now - STOPPED_PURCHASE_RETENTION,
                ),
                or_(
                    and_(
                        NumberOffer.number_id.is_(None),
                        NumberOffer.expires_at < now - QUOTE_RETENTION,
                        # A reminded quote is what limits the org to one
                        # top-up reminder per TOP_UP_REMINDER_GAP.
                        or_(
                            NumberOffer.reminded_at.is_(None),
                            NumberOffer.reminded_at < now - TOP_UP_REMINDER_GAP,
                        ),
                    ),
                    and_(
                        NumberOffer.number_id.is_not(None),
                        NumberOffer.expires_at < now - CONSUMED_QUOTE_RETENTION,
                    ),
                ),
            )
        )
        await db.commit()
        return result.rowcount or 0


def _awaits_reminder(now: datetime):
    """SQL: a quote short of credits with no reminder yet, or a purchase Hail
    buys on approval still waiting ``TOP_UP_REMINDER_GAP`` after its last one.
    That purchase ends 30 days after an approval could buy it, so its
    reminders do too."""
    return NumberOffer.short_of_funds_at.is_not(None) & (
        NumberOffer.reminded_at.is_(None)
        | (waiting_clause() & (NumberOffer.reminded_at <= now - TOP_UP_REMINDER_GAP))
    )


async def remind_short_of_funds() -> None:
    """Send the top-up reminders that are due. A quote is due when a Buy
    click on it was short of credits at least ``TOP_UP_REMINDER_DELAY`` ago
    and it was not bought; a purchase Hail buys on approval is due again each
    ``TOP_UP_REMINDER_GAP`` while credits are missing. Per organization, only its latest such quote is
    reminded, and only when the org bought no number since that click and
    got no reminder in the last ``TOP_UP_REMINDER_GAP``; its other waiting
    quotes are dropped. ``reminded_at`` is committed before the website is
    asked, so a reminder is sent at most once. Fresh session per org."""
    now = datetime.now(timezone.utc)
    async with session_scope() as db:
        orgs = (
            (
                await db.execute(
                    select(NumberOffer.organization_id)
                    .where(
                        _awaits_reminder(now),
                        NumberOffer.short_of_funds_at <= now - TOP_UP_REMINDER_DELAY,
                    )
                    .distinct()
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
    for org in orgs:
        try:
            async with session_scope() as db:
                await _remind_org(db, org, now)
        except Exception:
            logger.warning(
                "Top-up reminder failed: organization=%s; will retry",
                org,
                exc_info=True,
            )


async def _remind_org(db: AsyncSession, org: UUID, now: datetime) -> None:
    await org_lock(db, org)
    waiting = (
        (
            await db.execute(
                select(NumberOffer)
                .where(
                    NumberOffer.organization_id == org,
                    _awaits_reminder(now),
                )
                .order_by(NumberOffer.short_of_funds_at.desc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    due = [q for q in waiting if q.short_of_funds_at <= now - TOP_UP_REMINDER_DELAY]
    if not due:
        await db.commit()
        return
    latest = due[0]
    # Since the click, or since the last reminder for it.
    since = max(latest.short_of_funds_at, latest.reminded_at or _LONG_AGO)
    bought = (
        await db.execute(
            select(PhoneNumber.id)
            .where(
                PhoneNumber.organization_id == org,
                PhoneNumber.created_at >= since,
                PhoneNumber.provisioning_state != "failed",
                # Bought numbers only: a connected phone-system number is
                # not the purchase the reminder is about.
                PhoneNumber.provisioning_metadata.has_key("offer"),
            )
            .limit(1)
        )
    ).first()
    recent = (
        await db.execute(
            select(NumberOffer.id)
            .where(
                NumberOffer.organization_id == org,
                NumberOffer.reminded_at > now - TOP_UP_REMINDER_GAP,
            )
            .limit(1)
        )
    ).first()
    pending = latest.buy_when_approved_at is not None
    offer = CarrierOffer.model_validate(latest.offer)
    need = offer.monthly_cents + offer.setup_cents
    need -= await plan_number_cents(db, org, offer.monthly_cents)
    held = await held_for(db, latest) if pending else 0
    send = (
        latest.number_id is None
        and not bought
        and not recent
        # The plan pays all of it by now: Hail buys it with no top-up.
        and not (pending and need <= 0)
        # Its verification is saved on hold and asks for the payment itself.
        and held is not None
        and not await org_is_closed(db, org)
    )
    shortfall = 0
    if send:
        # As in acquire_offer's 402: a verification's open hold pays toward
        # the purchase.
        if not pending:
            # With several approvals the buyer picks one; the largest hold
            # never asks for more than the purchase needs.
            holds = await verification_hold.open_holds(
                db,
                org,
                [
                    a.row_id
                    for a in offer.approvals
                    if a.subject_type in offer.subject_types
                ],
            )
            held = max(holds.values(), default=0)
        shortfall = max(0, need - (await get_balance_cents(db, org) + held))
        # Again only while credits are missing: Hail buys a covered one.
        send = shortfall > 0 or latest.reminded_at is None
    # Every due quote is settled now: the latest one is reminded or dropped,
    # the older ones are dropped. Quotes not yet due keep waiting. A dropped
    # purchase is marked again by the next pass that is short; a quote is not,
    # so a purchase never drops one.
    for q in due:
        if send and q is latest:
            q.reminded_at = now
        elif q is latest or not pending or q.buy_when_approved_at is not None:
            q.short_of_funds_at = None
    await db.commit()
    if send:
        notify_number_top_up_reminder(str(latest.id), int(shortfall))


_sms_services_refreshed = False


async def sync_sms_setup() -> None:
    """Keep SMS set up without anyone clicking: retry numbers whose setup
    failed (no messaging service yet), and once per process set every
    existing service's own settings again, so a service made before its
    inbound webhook existed, or after HAIL_API_URL changed, still delivers.
    A fresh session and the org lock per number: one carrier failure cannot
    stall the rest."""
    global _sms_services_refreshed
    async with session_scope() as db:
        pending = (
            (
                await db.execute(
                    select(PhoneNumber.id)
                    .where(
                        PhoneNumber.provisioning_state == "active",
                        PhoneNumber.messaging_service_sid.is_(None),
                        PhoneNumber.capabilities.any("sms"),
                        # Never set up a closed org's number: it is released.
                        ~org_closed(
                            PhoneNumber.organization_id, datetime.now(timezone.utc)
                        ),
                    )
                    .limit(50)
                )
            )
            .scalars()
            .all()
        )
        refresh: list = []
        if not _sms_services_refreshed:
            refresh = list(
                (
                    await db.execute(
                        select(PhoneNumber.id)
                        .where(
                            PhoneNumber.provisioning_state == "active",
                            PhoneNumber.messaging_service_sid.is_not(None),
                        )
                        .distinct(PhoneNumber.messaging_service_sid)
                        .order_by(PhoneNumber.messaging_service_sid)
                    )
                )
                .scalars()
                .all()
            )
    all_ok = True
    refresh_ids = set(refresh)
    for number_id in [*pending, *refresh]:
        try:
            async with session_scope() as db:
                number = await db.get(PhoneNumber, number_id)
                if number is None:
                    continue
                await org_lock(db, number.organization_id)
                await db.refresh(number)
                if number.provisioning_state != "active":
                    continue
                if number_id in refresh_ids:
                    await sms_setup.refresh_sms(number)
                else:
                    await sms_setup.ensure_sms(db, number)
                await db.commit()
        except sms_setup.SmsSetupError as exc:
            all_ok = False
            logger.warning("SMS setup retry failed (%s): %s", number_id, exc.stage)
        except Exception:
            all_ok = False
            logger.exception("SMS setup retry crashed for %s", number_id)
    if refresh and all_ok:
        _sms_services_refreshed = True
