"""Phone check codes Hail pays for, and every cap on them.

A free code is a welcome code (to the phone a new user's welcome call waits
for) or a trial code (to the phone a workspace with no number of its own
proves for its free trial calls). Each one is a row in ``free_code_sends``,
kept for good. :func:`reserve_free_code` counts every cap from those rows
under one lock and adds the row; the caller commits before any carrier
call, so the lock is held only to count and add. ``undo_code`` drops the
row of a send that never went out (:func:`forget_free_code`).

Welcome codes keep their own limits (``welcome_calls.awaits_proof``: one
welcome call per user and per phone, a few codes a day); they count toward
the trial caps of the workspace, the person and the phone, never toward the
caps across every workspace.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from hailhq.core.db import key_lock
from hailhq.core.models import FreeCodeSend
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Free trial codes per workspace, and per person across all their
# workspaces, ever. Enough to fix a typo in the phone and resend a few
# times; welcome codes count too.
FREE_TRIAL_CODES = 5
# Free codes (welcome and trial) to one phone a day, from every workspace.
FREE_TRIAL_CODES_PER_PHONE_DAY = 3
# Free trial codes across every workspace. A code text abroad can cost Hail
# tens of cents, and many signups can each ask for free codes to numbers
# that earn the fraudster money (SMS toll fraud). Real signups need a few
# free codes each: these leave room for a busy launch day while bounding
# the worst hour and day. Past them, a code needs credits or a plan, and
# the log line below asks for a look.
FREE_CODES_PER_HOUR = 60
FREE_CODES_PER_DAY = 400

FreeKind = Literal["welcome", "trial"]
# Why a trial code is not free: the workspace or the person used up their
# free codes for good, the phone had its free codes today, or every
# workspace together reached the hour or day cap (or no person asked).
FreeCodeRefusal = Literal["used_up", "phone_today", "capped"]

# The longest a code waits for the lock on free codes. The lock is held
# only to count and add a row (never across a carrier call), so a longer
# wait means trouble: the caller answers "try again" instead of piling up.
_LOCK_TIMEOUT = "3s"
_LOCK_KEY = "phone_check_free_codes"
# Postgres's lock_not_available.
_LOCK_NOT_AVAILABLE = "55P03"


class FreeCodesBusy(Exception):
    """The lock on free codes did not come within ``_LOCK_TIMEOUT``. The
    transaction is aborted: roll back."""


async def _lock(db: AsyncSession) -> None:
    """The lock on free codes, waited for at most ``_LOCK_TIMEOUT``. Taken
    last, after the workspace and phone locks ``issue_code`` takes."""
    await db.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    try:
        await key_lock(db, _LOCK_KEY)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise FreeCodesBusy() from exc
        raise
    # Later locks in this transaction (a pool line, a row) wait as usual.
    await db.execute(text("SET LOCAL lock_timeout = DEFAULT"))


async def _trial_room(
    db: AsyncSession,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    sent_at: datetime,
) -> FreeCodeRefusal | None:
    """Which cap on free codes refuses one more trial code, or None when
    it fits. Reaching the caps across every workspace is logged."""
    if user_id is None:
        return "capped"
    sent_at = sent_at.astimezone(UTC)
    hour, day = sent_at - timedelta(hours=1), sent_at - timedelta(days=1)
    is_trial = FreeCodeSend.kind == "trial"
    counts = (
        await db.execute(
            select(
                func.count().filter(FreeCodeSend.organization_id == organization_id),
                func.count().filter(FreeCodeSend.user_id == user_id),
                func.count().filter(
                    FreeCodeSend.phone_e164 == phone, FreeCodeSend.sent_at > day
                ),
                func.count().filter(is_trial, FreeCodeSend.sent_at > hour),
                func.count().filter(is_trial, FreeCodeSend.sent_at > day),
            ).where(
                (FreeCodeSend.organization_id == organization_id)
                | (FreeCodeSend.user_id == user_id)
                | (FreeCodeSend.phone_e164 == phone)
                | (FreeCodeSend.sent_at > day)
            )
        )
    ).one()
    workspace, person, to_phone, in_hour, in_day = counts
    if in_hour >= FREE_CODES_PER_HOUR or in_day >= FREE_CODES_PER_DAY:
        logger.error(
            "free code cap reached: %d free codes in the last hour, %d in "
            "the last day; codes now need credits or a plan",
            in_hour,
            in_day,
        )
        return "capped"
    if workspace >= FREE_TRIAL_CODES or person >= FREE_TRIAL_CODES:
        return "used_up"
    if to_phone >= FREE_TRIAL_CODES_PER_PHONE_DAY:
        return "phone_today"
    return None


async def trial_code_refusal(
    db: AsyncSession,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    now: datetime | None = None,
) -> FreeCodeRefusal | None:
    """The caps of :func:`reserve_free_code` for a trial code, read without
    the lock on free codes: a request with no room left pays (or is
    refused) before it issues a code, and never waits on that lock.
    :func:`reserve_free_code` counts again under the lock."""
    return await _trial_room(
        db,
        organization_id=organization_id,
        user_id=user_id,
        phone=phone,
        sent_at=now or datetime.now(UTC),
    )


async def reserve_free_code(
    db: AsyncSession,
    kind: FreeKind,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    sent_at: datetime,
) -> FreeCodeRefusal | None:
    """Count the caps on free codes and, when this ``kind`` of code fits,
    add its row and return None; else return the cap that refused it. A welcome code always fits (its limits are checked by the
    caller). A trial code fits while the workspace, the person asking (in
    every workspace, ever, whatever workspaces they belong to now) and the
    phone today are under their counts, and every workspace together is
    under the hour and day caps. A trial code with no person asking (an
    API key with no user) does not fit.

    Takes the lock on free codes; raises :class:`FreeCodesBusy` when it
    does not come in time. The caller commits before any carrier call."""
    await _lock(db)
    if kind == "trial" and (
        refusal := await _trial_room(
            db,
            organization_id=organization_id,
            user_id=user_id,
            phone=phone,
            sent_at=sent_at,
        )
    ):
        return refusal
    db.add(
        FreeCodeSend(
            kind=kind,
            organization_id=organization_id,
            user_id=user_id,
            phone_e164=phone,
            sent_at=sent_at.astimezone(UTC),
        )
    )
    await db.flush()
    return None


async def forget_free_code(
    db: AsyncSession, organization_id: UUID, phone: str, sent_at: str
) -> None:
    """Drop the free code row of a send that never went out (``sent_at``:
    the send's ``send_log`` time). Fewer rows only loosen the caps, so no
    lock on free codes is needed."""
    await db.execute(
        delete(FreeCodeSend).where(
            FreeCodeSend.organization_id == organization_id,
            FreeCodeSend.phone_e164 == phone,
            FreeCodeSend.sent_at == datetime.fromisoformat(sent_at),
        )
    )


__all__ = [
    "FREE_CODES_PER_DAY",
    "FREE_CODES_PER_HOUR",
    "FREE_TRIAL_CODES",
    "FREE_TRIAL_CODES_PER_PHONE_DAY",
    "FreeCodeRefusal",
    "FreeCodesBusy",
    "FreeKind",
    "forget_free_code",
    "reserve_free_code",
    "trial_code_refusal",
]
