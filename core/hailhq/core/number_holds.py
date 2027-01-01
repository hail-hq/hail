"""The number a workspace keeps in its cart (``number_holds``).

A hold keeps one picked number for one workspace for a short time: no other
workspace is offered it or can buy it. Where the carrier can reserve a
number (``Carrier.reserve``), nobody outside Hail can buy it either. That
part is best effort: a carrier that refuses or does not answer leaves
Hail's own hold as it is.

A hold buys nothing and is never needed to buy. Its time never starts over
by itself: asking again for a number that is still held changes nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from uuid import UUID

from hailhq.core.carrier_routing import carrier
from hailhq.core.db import key_lock
from hailhq.core.models import NumberHold, NumberOffer, PhoneNumber
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

HOLD_FOR = timedelta(minutes=10)
# While a payment page is open. Stripe keeps a Checkout page open for 30
# minutes at least, and the purchase comes right after the payment.
CHECKOUT_HOLD_FOR = timedelta(minutes=35)
# From the pick, however often it is extended: a buyer can open the payment
# page again, and nobody keeps a number off sale without buying it.
LONGEST_HOLD = timedelta(hours=2)


class NumberTaken(Exception):
    """Another workspace holds the number, or it is bought already."""


def active(hold: NumberHold | None) -> bool:
    return hold is not None and hold.expires_at > datetime.now(timezone.utc)


async def lock_number(db: AsyncSession, e164: str) -> None:
    """One writer at a time decides who gets a number. Taken after
    ``org_lock`` and before any quote row is locked, in every caller."""
    await key_lock(db, f"number-hold:{e164}")


async def held_by_others(
    db: AsyncSession, org: UUID, numbers: Collection[str]
) -> set[str]:
    """Which of ``numbers`` another workspace holds now."""
    if not numbers:
        return set()
    return set(
        await db.scalars(
            select(NumberHold.e164).where(
                NumberHold.e164.in_(numbers),
                NumberHold.organization_id != org,
                NumberHold.expires_at > datetime.now(timezone.utc),
            )
        )
    )


async def held_in_kind(
    db: AsyncSession, org: UUID, provider: str, country: str, number_type: str
) -> set[str]:
    """The numbers of one kind at one carrier that other workspaces hold now,
    for a search that picks a number by itself."""
    return set(
        await db.scalars(
            select(NumberHold.e164).where(
                NumberHold.provider == provider,
                NumberHold.country_code == country,
                NumberHold.number_type == number_type,
                NumberHold.organization_id != org,
                NumberHold.expires_at > datetime.now(timezone.utc),
            )
        )
    )


async def count_held(
    db: AsyncSession, org: UUID, country: str, number_types: Collection[str]
) -> int:
    """How many numbers of these types other workspaces hold now, at any
    carrier: a search asks each carrier for that many more."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(NumberHold)
            .where(
                NumberHold.country_code == country,
                NumberHold.number_type.in_(number_types),
                NumberHold.organization_id != org,
                NumberHold.expires_at > datetime.now(timezone.utc),
            )
        )
        or 0
    )


async def current_hold(db: AsyncSession, org: UUID) -> NumberHold | None:
    """The workspace's last hold, also one that ended."""
    return await db.get(NumberHold, org, populate_existing=True)


async def drop_hold(db: AsyncSession, org: UUID, e164: str) -> None:
    """Nothing is left to hold: the workspace bought the number, or it is
    gone. The caller commits. Waits for a request that changes the hold."""
    await _lock_cart(db, org)
    await db.execute(
        delete(NumberHold).where(
            NumberHold.organization_id == org, NumberHold.e164 == e164
        )
    )


async def _lock_cart(db: AsyncSession, org: UUID) -> None:
    # Not ``org_lock``: that one is held through carrier orders.
    await key_lock(db, f"number-hold-org:{org}")


async def hold_number(db: AsyncSession, org: UUID, quote: NumberOffer) -> NumberHold:
    """Hold the quoted number, in place of the one held before. Commits.
    ``NumberTaken`` when it is not free for this workspace."""
    offer = quote.offer
    e164 = offer["e164"]
    await _lock_cart(db, org)
    hold = await current_hold(db, org)
    if active(hold) and hold.e164 == e164:
        await db.commit()
        return hold
    await lock_number(db, e164)
    bought = await db.scalar(
        select(PhoneNumber.id)
        .where(
            PhoneNumber.e164 == e164,
            PhoneNumber.provisioning_state.not_in(("released", "failed")),
            # An unchecked phone system claim gives way to a purchase, so it
            # does not stop a hold.
            ~(
                (PhoneNumber.provider == "pbx")
                & (PhoneNumber.provisioning_state == "unverified")
            ),
        )
        .limit(1)
    )
    if bought or await held_by_others(db, org, [e164]):
        await db.rollback()
        raise NumberTaken(e164)
    now = datetime.now(timezone.utc)
    # A reservation outlives the hold it was made for, and the carrier
    # refuses a second one for the same number: this hold goes on with it.
    kept = (
        await db.execute(
            select(NumberHold.reservation_id, NumberHold.reserved_until)
            .where(
                NumberHold.e164 == e164,
                NumberHold.provider == offer["provider"],
                NumberHold.reserved_until > now,
            )
            .order_by(NumberHold.reserved_until.desc())
            .limit(1)
        )
    ).first()
    if hold is None:
        hold = NumberHold(organization_id=org)
        db.add(hold)
    hold.e164 = e164
    hold.country_code = offer["country_code"]
    hold.number_type = offer["number_type"]
    hold.provider = offer["provider"]
    hold.created_at = now
    hold.expires_at = now + HOLD_FOR
    hold.reservation_id, hold.reserved_until = kept or (None, None)
    await db.commit()
    await _reserve(db, hold)
    # No lock is held while the carrier answers: the workspace may have
    # picked another number, or given this one back. Say what it holds now.
    return await current_hold(db, org) or hold


async def extend_hold(db: AsyncSession, org: UUID, e164: str) -> NumberHold | None:
    """Keep the number while a payment page is open. Commits. None when the
    workspace does not hold it now, or has held it for too long."""
    await _lock_cart(db, org)
    # A hold that ends this moment is either made longer here or taken by
    # another workspace, never both.
    await lock_number(db, e164)
    hold = await current_hold(db, org)
    until = datetime.now(timezone.utc) + CHECKOUT_HOLD_FOR
    if not active(hold) or hold.e164 != e164 or until > hold.created_at + LONGEST_HOLD:
        await db.commit()
        return None
    hold.expires_at = max(hold.expires_at, until)
    await db.commit()
    await _reserve(db, hold)
    # No lock is held while the carrier answers: the workspace may have
    # picked another number, or given this one back.
    hold = await current_hold(db, org)
    return hold if active(hold) and hold.e164 == e164 else None


async def end_hold(db: AsyncSession, org: UUID) -> None:
    """Give the number back now. Commits. The row stays, with the carrier's
    reservation: the next hold of that number goes on with it."""
    await _lock_cart(db, org)
    hold = await current_hold(db, org)
    if active(hold):
        hold.expires_at = datetime.now(timezone.utc)
    await db.commit()


async def _reserve(db: AsyncSession, hold: NumberHold) -> NumberHold:
    """Make the carrier keep the number as long as Hail does, when it can.
    No transaction is open while the carrier answers."""
    at = carrier(hold.provider)
    if at.reserve is None or at.extend_reservation is None:
        return hold
    if hold.reserved_until is not None and hold.reserved_until >= hold.expires_at:
        return hold
    org, e164 = hold.organization_id, hold.e164
    had: tuple[str, datetime] | None = None
    if (
        hold.reservation_id
        and hold.reserved_until is not None
        and hold.reserved_until > datetime.now(timezone.utc)
    ):
        had = hold.reservation_id, hold.reserved_until
    made = had
    try:
        if made is None:
            made = await at.reserve(e164)
        # Also a new reservation can be shorter than a checkout, and one
        # about to end is still too short after one more stretch.
        for _ in range(2):
            if made[1] >= hold.expires_at:
                break
            made = await at.extend_reservation(made[0])
    except Exception:
        logger.warning(
            "Carrier did not reserve a held number: provider=%s",
            hold.provider,
            exc_info=True,
        )
    if made is None or made == had:
        return hold
    # Only the same number's hold: the workspace may have picked another.
    await db.execute(
        update(NumberHold)
        .where(NumberHold.organization_id == org, NumberHold.e164 == e164)
        .values(reservation_id=made[0], reserved_until=made[1])
    )
    await db.commit()
    return await current_hold(db, org) or hold
