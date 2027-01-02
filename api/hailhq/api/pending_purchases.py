"""Numbers Hail buys once their verification is approved.

A number that needs an ID or documents cannot be bought until a carrier
approves the buyer. The workspace asks Hail to buy it then: the quote of the
number it picked becomes a waiting purchase (``number_offers`` with
``buy_when_approved_at``), with who registers it (``buy_subject_type``) and
the most it agreed to pay for setup and the first month
(``buy_agreed_cents``). The quote keeps the number, its carrier, price and
place, and is not purged while it waits.

``buy_pending_purchases`` runs on each order reconciler pass. Once an
approved verification may buy it (``number_setup.buy_order``: who the number
is registered to), it buys:

1. the picked number, while it is free at no more than the agreed price;
2. else the cheapest number of the same carrier, type and buyer that does
   all the picked one does (calls, texts), at no more than the agreed
   price, first in the same place, then the same region,
   then anywhere in the country. A wider search needs an answer to the
   narrower one: it waits ``MAX_UNANSWERED_PLACE`` passes for it.

The purchase goes through ``acquire_offer``, the one purchase path, on the
waiting quote itself: its offer is replaced by the live one first, so a
crash or a second pass replays the consumed quote instead of buying twice.

Money: filing the verification set aside setup and the first month, less
what the plan pays toward one included number
(``hailhq.core.verification_hold``). The purchase uses that hold, charges the
number the usual way and takes any rest from the balance: with more
registrations than included numbers, a hold is less than its number costs.
Credits too short (the price rose to the
agreed limit, or the plan's included number went to another purchase): no
purchase, the quote is marked for the top-up reminder email (again each
``TOP_UP_REMINDER_GAP`` while it stays short), and the next pass tries again.
Nothing here charges a card. New credits go to it before a registration saved
on hold (``number_setup.short_purchases_cents``). Hail never buys above the
agreed price and never charges more than the balance holds.

Hail gives up (``buy_stopped_at``) when no number of that kind is free at
that price (``unavailable``), when credits stay short for
``HOLD_AFTER_APPROVAL_DAYS`` after the approval (``credits``, the day the
verification's hold goes back), when ``UNFILED_DAYS`` after the request no
verification that may buy it is approved, in review, saved on hold, or
refused with answers that can still be sent again (``expired``, also when the
account closed), when the workspace got the picked number another way and it is
active (``owned``, or bought when the purchase names an agent or a call flow,
which then goes on that number; a pass skips the purchase while that order runs), or when the
carrier did not complete the order (``failed``, set by ``finish_order``).
The website then emails the approval with the next step (pick another
number on the Numbers page, which gets the onboarding setup by itself).

The number the workspace picked stays in ``offer["picked"]`` once a pass
wrote a live offer on the quote: every pass searches around it, and the
list shows it. A pass that could not buy waits ``expires_at`` before it
searches again: the live offer's 10 minutes, or ``PENDING_RETRY_AFTER``
when credits were short, nothing fit, or a number was refused (later
searches skip it). ``MAX_REFUSALS`` such passes in a row stop it as
``unavailable``. A busy carrier or check (``RetryableError``) is neither, and
ends after the same days as a carrier that does not answer.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from uuid import UUID

from fastapi import HTTPException
from hailhq.api import number_setup
from hailhq.api.number_orders import (
    MAX_REFUSALS,
    NUMBER_TAKEN_DETAIL,
    PENDING_RETRY_AFTER,
    RetryableError,
    acquire_offer,
    load_quote,
)
from hailhq.api.number_setup import (
    buy_order,
    buyer,
    buys_now,
    connect_named_agent,
    made_for,
    may_buy_ever,
    newest_made,
    note_purchase_ended,
    pick_of,
    waiting_clause,
    waiting_state,
)
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.api.routes.verifications import (
    HOLD_AFTER_APPROVAL_DAYS,
    _number_answers_kept,
    approved_handles,
)
from hailhq.core.carrier_offer import (
    SEARCH_OFFERS_PER_CARRIER,
    Approval,
    CarrierOffer,
)
from hailhq.core.config import SELF_HOSTED_ORG_ID
from hailhq.core.db import org_lock, session_scope
from hailhq.core.internal_webhook import notify_verification_decided
from hailhq.core.models import CarrierVerification, NumberOffer, PhoneNumber
from hailhq.core.number_holds import held_in_kind
from hailhq.core.number_offers import discover_offers
from hailhq.core.providers.verification import get_verification_provider
from hailhq.core.regions import REGIONS
from hailhq.core.retention import org_is_closed
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# A waiting purchase no verification can buy any more (``_can_still_buy``)
# this long after it was asked for ends (``expired``).
UNFILED_DAYS = 30
# How long the live offer written on the waiting quote stays buyable; the
# purchase starts right after it is written.
_LIVE_QUOTE_FOR = timedelta(minutes=10)
# Passes (one an hour) that wait for the carrier to answer the search of the
# picked place or region, before the search goes on to a wider one.
MAX_UNANSWERED_PLACE = 3


class _PlaceUnanswered(Exception):
    """The carrier did not answer the search of the picked place."""


def waiting(row: NumberOffer) -> bool:
    return (
        row.buy_when_approved_at is not None
        and row.buy_stopped_at is None
        and row.number_id is None
    )


def _total(offer: CarrierOffer) -> int:
    return offer.setup_cents + offer.monthly_cents


# What passes keep on the waiting quote beside the offer.
_PASS_KEYS = frozenset(
    {
        "picked",
        "failed_orders",
        "refusals",
        "refused",
        "usable_since",
        "buys_with",
        "short",
        "place_unanswered",
    }
)
# Of these, the ones a pass keeps as they are when it writes a live offer.
_KEPT_KEYS = ("usable_since", "short")


def picked_offer(row: NumberOffer) -> dict:
    """The offer the workspace picked: kept under ``picked`` once a pass
    wrote a live offer on the quote, without the passes' counters."""
    offer = row.offer or {}
    return offer.get("picked") or {
        k: v for k, v in offer.items() if k not in _PASS_KEYS
    }


async def _usable_approvals(
    db: AsyncSession, row: NumberOffer, offer: CarrierOffer
) -> list[Approval]:
    """The approvals that buy the purchase now, best first (``buy_order``)."""
    state = await waiting_state(db, row.organization_id)
    order = buys_now(state.order(pick_of(row)))
    if not order:
        return []
    handles = await approved_handles(
        db,
        get_verification_provider,
        row.organization_id,
        offer.country_code,
        offer.number_type,
        [offer.provider],
    )
    by_id = {a.row_id: a for a in handles.get(offer.provider, [])}
    return [by_id[f.id] for f in order if f.id in by_id]


async def _approved_at(db: AsyncSession, verification_id: UUID) -> datetime | None:
    return await db.scalar(
        select(CarrierVerification.approved_at).where(
            CarrierVerification.id == verification_id
        )
    )


def _usable_since(row: NumberOffer, approved_at: datetime | None) -> datetime:
    """From when the days to top up count: the approval, the request, or the
    first pass that had an approval to buy with, whichever is last (an
    approval filed for another purchase is free only once that one ends).
    Kept on the quote; the caller commits."""
    now = datetime.now(timezone.utc)
    first = (row.offer or {}).get("usable_since")
    if first is None:
        row.offer = {
            **(row.offer or {}),
            "picked": picked_offer(row),
            "usable_since": now.isoformat(),
        }
    return max(
        datetime.fromisoformat(first) if first else now,
        approved_at or row.buy_when_approved_at,
        row.buy_when_approved_at,
    )


async def _pause_top_up_days(db: AsyncSession, quote_id: UUID, org: UUID) -> None:
    """No approval may buy it now (newer papers are in review): the days to
    top up count again from the next pass that has one (``_usable_since``)."""
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if waiting(row):
        row.offer = {k: v for k, v in (row.offer or {}).items() if k != "usable_since"}
    await db.commit()


async def _can_still_buy(db: AsyncSession, row: NumberOffer) -> bool:
    """The purchase can still happen: a verification may buy it
    (``may_buy_ever``), also one left to another waiting purchase, which may
    end without it, or a refused one made for it can still be sent again (Hail
    keeps its answers)."""
    state = await waiting_state(db, row.organization_id)
    pick = pick_of(row)
    if may_buy_ever(pick, state.filings, state.holds):
        return True
    made = [f for f in state.filings if made_for(f, pick)]
    return bool(await _can_be_sent_again(db, made))


async def _can_be_sent_again(db: AsyncSession, filings: Sequence) -> set[UUID]:
    """The refused ones of ``filings`` whose answers Hail still keeps."""
    refused = [f.id for f in filings if f.state == "rejected"]
    if not refused:
        return set()
    now = datetime.now(timezone.utc)
    rows = await db.scalars(
        select(CarrierVerification).where(CarrierVerification.id.in_(refused))
    )
    return {r.id for r in rows if _number_answers_kept(r, now)}


class Papers(NamedTuple):
    """The verification a waiting purchase shows (``papers_by_purchase``)."""

    id: UUID | None = None
    state: str | None = None
    set_aside_cents: int = 0
    # Set until the papers had time to come (``PAPERS_COME_WITHIN``): when that is.
    buys_after: datetime | None = None


async def papers_by_purchase(db: AsyncSession, org: UUID) -> dict[UUID, Papers]:
    """For each waiting purchase (by quote id): the verification that buys it
    (``buyer``) and the credit set aside for it, as if Hail bought them in
    turn: a hold pays the first one that uses it. With none that may buy now:
    the one that may once the papers had time to come, else one left to
    another purchase (``may_buy_ever``), with no hold counted, else the refused
    one made for the purchase that can be sent again. None at all: it needs
    papers."""
    state = await waiting_state(db, org)
    again = await _can_be_sent_again(db, state.filings)
    holds = dict(state.holds)
    # As ``holds``, also without those that pay a purchase bought later: the
    # next one then goes to another verification, as when Hail buys them.
    later_holds = dict(state.holds)
    out: dict[UUID, Papers] = {}
    for pick in state.picks:
        filing = buyer(pick, state.order(pick, holds))
        if filing:
            out[pick.quote_id] = Papers(filing.id, filing.state, holds[filing.id])
            holds[filing.id] = later_holds[filing.id] = 0
            continue
        later = buyer(
            pick,
            buy_order(pick, state.filings, state.picks, later_holds, later=True)
            or may_buy_ever(pick, state.filings, later_holds),
        )
        if later:
            later_holds[later.id] = 0
            after = pick.asked_at + number_setup.PAPERS_COME_WITHIN
            waits = (
                newest_made(pick, state.filings) is None
                and datetime.now(timezone.utc) < after
            )
            out[pick.quote_id] = Papers(
                later.id, later.state, buys_after=after if waits else None
            )
            continue
        refused = (f for f in state.filings if f.id in again and made_for(f, pick))
        found = next(refused, None)
        out[pick.quote_id] = Papers(found.id, found.state) if found else Papers()
    return out


async def _live_offer(
    row: NumberOffer,
    offer: CarrierOffer,
    approvals: dict[str, list[Approval]],
    others: set[str] = frozenset(),
    missed: dict[str, int] | None = None,
) -> CarrierOffer | None | bool:
    """The number to buy now: the picked one, else the closest of its kind
    (place, then region, then country), at no more than the agreed price
    (setup and first month) nor the picked monthly fee, and ready for the
    buyer. None: nothing fits. False: the carrier did not answer the
    country-wide search (try again later). ``_PlaceUnanswered``: nor a
    narrower one. That goes on to the wider search only when the carrier has
    not answered it for ``MAX_UNANSWERED_PLACE`` passes in a row (a place it
    cannot read): ``missed`` counts them per search, for the caller to keep."""
    missed = {} if missed is None else missed
    limit = row.buy_agreed_cents or 0

    # Numbers a pass was refused (taken, or another workspace's order on it).
    refused = set((row.offer or {}).get("refused") or [])
    # Never a number another waiting purchase of the workspace picked.
    taken = others - {offer.e164}

    def fits(o: CarrierOffer) -> bool:
        return (
            o.e164 not in refused
            and o.e164 not in taken
            and o.provider == offer.provider
            and o.readiness == "ready"
            and o.e164 is not None
            and not o.by_request
            # A replacement does all the picked number does (calls, texts),
            # also what the search did not ask for.
            and (o.e164 == offer.e164 or set(offer.capabilities) <= set(o.capabilities))
            and _total(o) <= limit
            # Never a higher monthly fee than the pick: it is paid every month.
            and o.monthly_cents <= offer.monthly_cents
            # The same documents: the approval's hold pays for it. A number
            # that needs none would be paid in full beside the hold.
            and row.buy_subject_type in (o.subject_types or [])
        )

    local = offer.number_type == "local"
    # Carriers filter by region only where it is a state code (REGIONS).
    # Elsewhere it is a name that a carrier may not read, or ignore: the
    # city is asked for alone, and the region is checked on the answers.
    by_code = offer.country_code in REGIONS
    searches = [
        *(
            [{"e164": offer.e164, "city": offer.locality}]
            if offer.e164 not in refused
            else []
        ),
        *(
            [
                {
                    "city": offer.locality,
                    **({"region": offer.region} if by_code else {}),
                }
            ]
            if local and offer.locality
            else []
        ),
        *([{"region": offer.region}] if local and offer.region else []),
        {},
    ]
    for search in searches:
        # None: the picked number itself, or the whole country.
        place = (
            None
            if search.get("e164")
            else next((k for k in ("city", "region") if search.get(k)), None)
        )
        live, unavailable = await discover_offers(
            row.organization_id,
            offer.country_code,
            offer.number_type,
            # A replacement does all the picked number does, also what the
            # customer's search did not ask for.
            (
                (row.offer or {}).get("requested_capabilities") or offer.capabilities
                if search.get("e164")
                else offer.capabilities
            ),
            providers=[offer.provider],
            approvals=approvals,
            # More than a carrier's usual few: the first ones may be dearer,
            # refused before, picked by another purchase, or on hold.
            count=(
                None
                if search.get("e164")
                else min(SEARCH_OFFERS_PER_CARRIER + len(taken), 50)
            ),
            **search,
        )
        if offer.provider in unavailable:
            # The picked number or the whole country unknown: wait, never a
            # different number in place of one that may still be free.
            if place is None:
                return False
            missed[place] = missed.get(place, 0) + 1
            if missed[place] <= MAX_UNANSWERED_PLACE:
                raise _PlaceUnanswered
            continue
        missed.pop(place, None)
        found = sorted((o for o in live if fits(o)), key=_total)
        if search and not by_code and offer.region and not search.get("e164"):
            # A city of the same name in another region is another place. A
            # number with no region counts only for the city search.
            found = [
                o
                for o in found
                if o.region == offer.region or (o.region is None and search.get("city"))
            ]
        if search.get("e164"):
            found = [o for o in found if o.e164 == offer.e164]
        if found:
            return found[0]
    return None


async def _stop(db: AsyncSession, quote_id: UUID, org: UUID, reason: str) -> bool:
    """End the purchase under the org lock, the lock a cancel or a create
    takes: only while it still waits. True when it ended here."""
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if not waiting(row):
        await db.commit()
        return False
    row.buy_stopped_at = datetime.now(timezone.utc)
    row.buy_stopped_reason = reason
    # No top-up reminder for a number Hail no longer buys.
    row.short_of_funds_at = None
    if reason == "owned":
        # The workspace bought the picked number itself: the setup counts
        # from that number, so it goes on it, never on an older one.
        owned_at = await db.scalar(
            select(PhoneNumber.created_at)
            .where(
                PhoneNumber.organization_id == org,
                PhoneNumber.e164 == picked_offer(row).get("e164"),
                held_number(),
            )
            .order_by(PhoneNumber.created_at.desc())
            .limit(1)
        )
        if owned_at is not None:
            await note_purchase_ended(db, row, owned_at)
    else:
        await note_purchase_ended(db, row, row.buy_stopped_at)
    await db.commit()
    return True


def held_number():
    """A number the workspace holds: not released or failed, and not an
    unchecked phone-system claim (a purchase takes its place, as on a
    console purchase)."""
    return PhoneNumber.provisioning_state.not_in(("released", "failed")) & ~(
        (PhoneNumber.provider == "pbx")
        & (PhoneNumber.provisioning_state == "unverified")
    )


async def held_state(db: AsyncSession, org: UUID, e164: str | None) -> str | None:
    """How the workspace holds this number (bought another way): "active",
    "pending" (its order can still fail), or None when it does not."""
    if e164 is None:
        return None
    return await db.scalar(
        select(PhoneNumber.provisioning_state)
        .where(
            PhoneNumber.organization_id == org,
            PhoneNumber.e164 == e164,
            held_number(),
        )
        .limit(1)
    )


async def _credits_ran_out(
    db: AsyncSession,
    quote_id: UUID,
    org: UUID,
    approval: Approval,
    approved_at: datetime | None,
) -> None:
    """Credits still short ``HOLD_AFTER_APPROVAL_DAYS`` after the approval
    could buy it (``_usable_since``): the purchase ends."""
    # The lock a cancel takes: a cancel's restored pick is never overwritten.
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if not waiting(row):
        await db.commit()
        return
    since = _usable_since(row, approved_at)
    # No new search for an hour: the top-up reminder asks for credits. A
    # number fit, so refusals count again from zero (only in a row count).
    row.expires_at = datetime.now(timezone.utc) + PENDING_RETRY_AFTER
    # Short: a top-up goes to it first (number_setup.short_purchases_cents).
    row.offer = {**(row.offer or {}), "refusals": 0, "short": True}
    if since < datetime.now(timezone.utc) - timedelta(
        days=HOLD_AFTER_APPROVAL_DAYS
    ) and await _stop(db, quote_id, org, "credits"):
        notify_verification_decided(str(approval.row_id))
    else:
        await db.commit()


async def buy_one(db: AsyncSession, quote_id: UUID) -> None:
    """One pass over one waiting purchase (module doc). Raises only for an
    unexpected fault; the caller logs it and the next pass tries again."""
    row = await db.get(NumberOffer, quote_id)
    if row is None or not waiting(row):
        return
    org = row.organization_id
    now = datetime.now(timezone.utc)
    if row.expires_at > now:
        # A pass wrote a live offer or was refused a moment ago.
        await db.rollback()
        return
    if await org_is_closed(db, org):
        await _stop(db, quote_id, org, "expired")
        return
    picked = picked_offer(row)
    offer = CarrierOffer.model_validate(picked)
    held = await held_state(db, org, offer.e164)
    if held == "active" and row.buy_agent_owes is not None:
        # Its agent or call flow goes on the number the workspace got itself: the
        # purchase ends as bought.
        owned = await db.scalar(
            select(PhoneNumber.id).where(
                PhoneNumber.organization_id == org,
                PhoneNumber.e164 == offer.e164,
                PhoneNumber.provisioning_state == "active",
            )
        )
        if owned is not None:
            await connect_named_agent(db, owned)
        return
    if held == "active":
        await _stop(db, quote_id, org, "owned")
        return
    if held is not None:
        # The workspace's own order of it runs: it can still fail.
        await db.rollback()
        return
    usable = await _usable_approvals(db, row, offer)
    if not usable:
        if row.buy_when_approved_at < now - timedelta(
            days=UNFILED_DAYS
        ) and not await _can_still_buy(db, row):
            await _stop(db, quote_id, org, "expired")
        elif "usable_since" in (row.offer or {}):
            await _pause_top_up_days(db, quote_id, org)
        else:
            await db.rollback()
        return
    approval = usable[0]
    approved_at = await _approved_at(db, approval.row_id)
    # The buyer the approval was picked for.
    subject = row.buy_subject_type
    # The numbers the workspace's other waiting purchases picked: never
    # bought for this one, or the other would stop as owned.
    picks = await db.execute(
        select(
            NumberOffer.offer["picked"]["e164"].astext,
            NumberOffer.offer["e164"].astext,
        ).where(
            NumberOffer.organization_id == org,
            NumberOffer.id != quote_id,
            waiting_clause(),
        )
    )
    others = {e164 for pair in picks for e164 in pair if e164}
    # Nor one another workspace has on hold: the next closest is bought. The
    # picked number itself is waited for (_live_offer never leaves it out).
    others |= await held_in_kind(
        db, org, offer.provider, offer.country_code, offer.number_type
    )
    # The carrier lookups take seconds: no transaction stays open.
    await db.commit()
    missed = dict((row.offer or {}).get("place_unanswered") or {})
    try:
        live = await _live_offer(row, offer, {offer.provider: usable}, others, missed)
    except _PlaceUnanswered:
        live = False
    if live is False:
        # The carrier did not answer: the next search waits an hour, up to
        # the hold's days after the approval, then stops.
        await _wait(db, quote_id, org, approval, approved_at, missed=missed)
        return
    if live is None:
        await _refused(
            db,
            quote_id,
            org,
            approval,
            "no number of that kind at the price",
            missed=missed,
        )
        return
    # The best approval the carrier accepts for this very number: one may
    # miss a document that another number of the same kind asks for.
    accepted = {a.row_id for a in live.approvals}
    chosen = next((a for a in usable if a.row_id in accepted), approval)
    if chosen is not approval:
        approval = chosen
        approved_at = await _approved_at(db, approval.row_id)
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if not waiting(row) or row.buy_subject_type != subject:
        # Cancelled, or asked for another buyer meanwhile: the next pass.
        await db.commit()
        return
    if await held_state(db, org, offer.e164) is not None:
        # Bought another way during the search: never a second number. The
        # next pass ends the purchase once that number is active.
        await db.commit()
        return
    # The waiting quote now holds the live offer: the purchase reads it,
    # and a replay finds it consumed. The pick stays beside it. Until it
    # expires, no pass searches again (also after a 402: credits short).
    row.offer = {
        **live.model_dump(mode="json"),
        "requested_capabilities": picked.get("requested_capabilities")
        or live.capabilities,
        "picked": picked,
        "failed_orders": (row.offer or {}).get("failed_orders", 0),
        "refusals": (row.offer or {}).get("refusals", 0),
        "refused": (row.offer or {}).get("refused", []),
        # What the credit check counts, for the reminder and the list.
        "buys_with": str(approval.row_id),
        "place_unanswered": missed,
        **{k: v for k, v in (row.offer or {}).items() if k in _KEPT_KEYS},
    }
    row.expires_at = datetime.now(timezone.utc) + _LIVE_QUOTE_FOR
    await db.commit()
    try:
        number = await acquire_offer(
            db,
            org,
            quote_id,
            country=live.country_code,
            kind=None,
            billed=org != SELF_HOSTED_ORG_ID,
            subject_type=subject,
            verification_id=approval.row_id,
            pending=True,
            # An unchecked phone system claim on the number gives way, as on
            # a purchase from the console.
            lk=await get_livekit_optional(),
        )
    except RetryableError as exc:
        # The carrier or a check was busy: the number is not refused; a pass
        # tries again soon, for as many days as one that finds no answer.
        await db.rollback()
        logger.info("pending purchase %s waits: %s", quote_id, exc.detail)
        await _wait(
            db, quote_id, org, approval, approved_at, retry_after=_LIVE_QUOTE_FOR
        )
        return
    except HTTPException as exc:
        await db.rollback()
        if exc.status_code == 402:
            # acquire_offer marked the quote for the top-up reminder.
            await _credits_ran_out(db, quote_id, org, approval, approved_at)
            return
        # Taken by the workspace's own order: that can still fail, so the
        # number is not skipped for good.
        own = await held_state(db, org, live.e164) is not None
        # Only a refusal of the number itself (taken, gone, price changed)
        # skips it; one about the buyer (422) or the approval does not.
        await _refused(
            db,
            quote_id,
            org,
            approval,
            f"{exc.status_code} {exc.detail}",
            (
                # Taken only: a changed offer may be one lookup that missed
                # a number still free; the price check skips a dearer one.
                live.e164
                if exc.status_code == 409
                and exc.detail == NUMBER_TAKEN_DETAIL
                and not own
                else None
            ),
        )
        return
    logger.info(
        "pending purchase %s bought number %s (%s)",
        quote_id,
        number.id,
        number.provisioning_state,
    )


async def _wait(
    db: AsyncSession,
    quote_id: UUID,
    org: UUID,
    approval: Approval,
    approved_at: datetime | None,
    *,
    missed: dict[str, int] | None = None,
    retry_after: timedelta = PENDING_RETRY_AFTER,
) -> None:
    """The carrier did not answer: the next pass searches ``retry_after``
    from now. ``missed``: the place searches with no answer, as
    ``_live_offer`` counts them. ``HOLD_AFTER_APPROVAL_DAYS`` after the
    approval could buy it (``_usable_since``), it stops as
    ``unavailable``: never a purchase months later."""
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if not waiting(row):
        await db.commit()
        return
    now = datetime.now(timezone.utc)
    since = _usable_since(row, approved_at)
    if now - since > timedelta(days=HOLD_AFTER_APPROVAL_DAYS):
        await db.commit()
        if await _stop(db, quote_id, org, "unavailable"):
            notify_verification_decided(str(approval.row_id))
        return
    row.expires_at = now + retry_after
    if missed is not None:
        row.offer = {**(row.offer or {}), "place_unanswered": missed}
    await db.commit()


async def _refused(
    db: AsyncSession,
    quote_id: UUID,
    org: UUID,
    approval: Approval,
    why: str,
    e164: str | None = None,
    missed: dict[str, int] | None = None,
) -> None:
    """Nothing fit, or the purchase of ``e164`` was refused (taken, changed,
    a carrier or Hail rule): a later pass searches again,
    ``PENDING_RETRY_AFTER`` from now, without that number. After
    ``MAX_REFUSALS`` such passes in a row it stops as ``unavailable``."""
    logger.info("pending purchase %s not bought yet: %s", quote_id, why)
    await org_lock(db, org)
    row = await load_quote(db, org, quote_id)
    if not waiting(row):
        await db.commit()
        return
    refusals = int((row.offer or {}).get("refusals") or 0) + 1
    if refusals >= MAX_REFUSALS:
        await db.commit()
        if await _stop(db, quote_id, org, "unavailable"):
            notify_verification_decided(str(approval.row_id))
        return
    stored = row.offer or {}
    skip = [*stored.get("refused", []), *([e164] if e164 else [])]
    row.offer = {**stored, "refusals": refusals, "refused": skip}
    if missed is not None:
        row.offer = {**row.offer, "place_unanswered": missed}
    row.expires_at = datetime.now(timezone.utc) + PENDING_RETRY_AFTER
    await db.commit()


async def buy_pending_purchases() -> None:
    """Background pass: each waiting purchase, in a fresh session, so one
    failure never stalls the others."""
    async with session_scope() as db:
        ids = list(
            (
                await db.execute(
                    select(NumberOffer.id)
                    .where(waiting_clause())
                    .order_by(NumberOffer.buy_when_approved_at)
                )
            ).scalars()
        )
    for quote_id in ids:
        async with session_scope() as db:
            try:
                await buy_one(db, quote_id)
            except Exception:
                await db.rollback()
                logger.exception("pending purchase %s pass failed", quote_id)
