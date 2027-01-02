"""Trial calls: a workspace with no number of its own that can place calls
tries Hail with a few free calls from a Hail pool number, the way trial
texts work (``hailhq.core.sms_trial``). A trial call goes only to a phone the
workspace proved it answers by typing back a code
(:func:`hailhq.core.pool.phone_proved_by_code`: a phone check, the welcome
code, or the verified trial texting phone), so the pool number never reaches
anyone else, and only in a country Hail sells numbers in
(:func:`in_sold_country`): a trial texting phone can be in any country Hail can
text. Trial calls share the workspace's free seconds and carrier cost with its
other free calls (``hailhq.core.free_tests``), and end once it paid. A
workspace gets
``CALL_TRIAL_LIMIT`` trial calls, ever, and one phone gets as many across
every workspace, so new workspaces cannot add up free calls to one phone.
After that, calls need a number of the workspace's own.

Trial calls are free and need no credits. The call row carries
``CALL_TRIAL_META`` and ``billed: False``; the in-call routes still ask for
funds before a text or email (each is billed like any other) and never dial
a third party from a trial call. Hail's welcome call is a call Hail places,
not the workspace, and never counts."""

from __future__ import annotations

import enum
import logging
import math
from datetime import UTC, datetime, timedelta
from uuid import UUID

from hailhq.core.billing import has_paid
from hailhq.core.db import key_lock, org_lock
from hailhq.core.free_tests import (
    MIN_PHONE_SECONDS,
    FreeCallsLeft,
    free_calls_left,
    lines_over_cost,
    phone_call_fits,
)
from hailhq.core.handover import country_of
from hailhq.core.models import Call
from hailhq.core.pool import phone_proved_by_code, proved_phones
from hailhq.core.schemas import CALL_TRIAL_META, TERMINAL_CALL_STATUSES
from hailhq.core.telephony_catalog import sells_in
from sqlalchemy import Update, and_, cast, func, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Trial calls per workspace, ever, and per phone across every workspace.
CALL_TRIAL_LIMIT = 5
# Trial calls per hour, of one workspace or to one phone from any workspace,
# that may end before their dial. They leave the trial unused, but each takes
# a pool line and a worker, and a broken provider key can cause them at will.
UNDIALED_PER_HOUR = 10
_UNDIALED_WINDOW = timedelta(hours=1)
# The ``CALL_TRIAL_META`` value of a trial call whose dial started
# (:func:`mark_dialed`, committed before the dial). A dialed call used the
# trial, even when its dial failed (it may have rung). So did a call not
# ended yet. An ended call without the mark never dialed, whatever ended it
# (the API, the worker, or an API restart mid setup): it did not use the
# trial.
_DIALED_VALUE = "dialed"
_DIALED = Call.metadata_[CALL_TRIAL_META].astext == _DIALED_VALUE
_ENDED = Call.status.in_(TERMINAL_CALL_STATUSES)
_COUNTS = or_(_DIALED, ~_ENDED)
_NOT_DIALED = and_(_ENDED, ~_DIALED)


def mark_dialed(call_id: UUID) -> Update:
    """The update that marks a trial call's dial as started. POST /calls
    runs and commits it right before the dial. No effect on a call that is
    not a trial call."""
    return (
        update(Call)
        .where(Call.id == call_id, Call.metadata_.has_key(CALL_TRIAL_META))
        .values(
            {
                Call.metadata_: Call.metadata_.concat(
                    cast({CALL_TRIAL_META: _DIALED_VALUE}, JSONB)
                )
            }
        )
        .execution_options(synchronize_session=False)
    )


class TrialRefusal(enum.Enum):
    """Why a call with no number of the workspace's own is not a trial call.
    The value is the refusal's ``reason`` code."""

    NOT_PROVED = "trial_phone_not_proved"
    # The workspace paid: calls go out from a number of its own.
    PAID = "no_calling_number"
    # The phone is in a country Hail sells no numbers in, or costs more to
    # call than a free call may.
    COUNTRY = "trial_country_not_served"
    NONE_LEFT = "trial_calls_used"
    PHONE_USED = "trial_phone_calls_used"
    # One trial call at a time per workspace.
    IN_PROGRESS = "trial_call_in_progress"
    # UNDIALED_PER_HOUR reached: a wait, never a used trial.
    KEEPS_FAILING = "trial_calls_keep_failing"


def in_sold_country(phone: str) -> bool:
    """``phone`` is in a country Hail sells numbers in: the guard of phone
    checks, the welcome call, free trial calls and free browser test texts.
    Elsewhere they can cost many times more."""
    country = country_of(phone)
    try:
        return country is not None and sells_in(country)
    except Exception:  # e.g. a missing catalog file
        logger.warning("catalog unreadable for a free call or text", exc_info=True)
        return False


# The literal key, as in the partial index ``calls_trial_to_idx``: a bound
# key cannot match its predicate in a generic plan.
_IS_TRIAL = Call.metadata_.op("?")(literal_column(f"'{CALL_TRIAL_META}'"))


def _used(*where):
    return select(func.count()).select_from(Call).where(_IS_TRIAL, *where)


async def trial_calls_used(db: AsyncSession, organization_id: UUID) -> int:
    """Trial calls this workspace used: queued and live ones, and ended ones
    whose dial started, answered or not. A call that ended before its dial
    does not count."""
    return (
        await db.execute(_used(Call.organization_id == organization_id, _COUNTS))
    ).scalar_one()


async def _phone_trial_calls(db: AsyncSession, phone: str) -> int:
    """Trial calls to ``phone`` from every workspace."""
    return (await db.execute(_used(Call.to_e164 == phone, _COUNTS))).scalar_one()


async def _live_trial_calls(db: AsyncSession, organization_id: UUID) -> int:
    """This workspace's trial calls not ended yet."""
    return (
        await db.execute(
            _used(
                Call.organization_id == organization_id,
                Call.status.not_in(TERMINAL_CALL_STATUSES),
            )
        )
    ).scalar_one()


async def _undialed_last_hour(
    db: AsyncSession, organization_id: UUID, phone: str
) -> int:
    """Trial calls of the last hour, of this workspace or to ``phone`` from
    any workspace, that ended before their dial."""
    return (
        await db.execute(
            _used(
                or_(Call.organization_id == organization_id, Call.to_e164 == phone),
                _NOT_DIALED,
                Call.created_at > func.now() - _UNDIALED_WINDOW,
            )
        )
    ).scalar_one()


async def undialed_wait(
    db: AsyncSession, organization_id: UUID, phones: list[str]
) -> int | None:
    """Seconds until a trial call to one of ``phones`` gets past the
    ``KEEPS_FAILING`` wait of :func:`trial_call_refusal` (the same count:
    trial calls of the workspace, or to that phone, that ended before their
    dial in the last hour). None when a call to one of them gets past it
    now, or there is no phone. Read on the database's clock, as the
    refusal is."""
    if not phones:
        return None
    rows = (
        await db.execute(
            select(Call.organization_id, Call.to_e164, Call.created_at, func.now())
            .where(
                _IS_TRIAL,
                _NOT_DIALED,
                or_(Call.organization_id == organization_id, Call.to_e164.in_(phones)),
                Call.created_at > func.now() - _UNDIALED_WINDOW,
            )
            .order_by(Call.created_at)
        )
    ).all()
    waits = []
    for phone in phones:
        times = [
            r.created_at
            for r in rows
            if r.organization_id == organization_id or r.to_e164 == phone
        ]
        if len(times) < UNDIALED_PER_HOUR:
            return None
        # The call that must leave the hour for the count to drop under
        # the limit.
        until = times[len(times) - UNDIALED_PER_HOUR] + _UNDIALED_WINDOW
        waits.append(max(math.ceil((until - rows[0][3]).total_seconds()), 1))
    return min(waits)


async def trial_call_refusal(
    db: AsyncSession, organization_id: UUID, to: str, *, lock: bool
) -> TrialRefusal | None:
    """None when a call to ``to`` may be a trial call, else why not.

    With ``lock``, the answer holds until the transaction ends: it takes
    the workspace's ``org_lock``, then a lock on the phone, so two calls at
    the same moment cannot both take the last trial call. Insert the call
    row with ``CALL_TRIAL_META`` and commit in this same transaction. Read
    once without the lock first, so a refused call never waits on it."""
    if await has_paid(db, organization_id):
        return TrialRefusal.PAID
    if not await phone_proved_by_code(db, organization_id, to):
        return TrialRefusal.NOT_PROVED
    if not in_sold_country(to):
        return TrialRefusal.COUNTRY
    # Not under the lock: it can ask the carrier.
    if not lock and await lines_over_cost(db, to) is None:
        return TrialRefusal.COUNTRY
    if lock:
        await org_lock(db, organization_id)
        await key_lock(db, f"call_trial_phone:{to}")
    if await trial_calls_used(db, organization_id) >= CALL_TRIAL_LIMIT:
        return TrialRefusal.NONE_LEFT
    if await _phone_trial_calls(db, to) >= CALL_TRIAL_LIMIT:
        return TrialRefusal.PHONE_USED
    if await _live_trial_calls(db, organization_id) > 0:
        return TrialRefusal.IN_PROGRESS
    if await _undialed_last_hour(db, organization_id, to) >= UNDIALED_PER_HOUR:
        return TrialRefusal.KEEPS_FAILING
    left = await free_calls_left(db, organization_id, datetime.now(UTC))
    return none_left(left) if left.seconds < MIN_PHONE_SECONDS else None


def none_left(left: FreeCallsLeft) -> TrialRefusal:
    """The refusal when the workspace's free calls leave no phone call: a
    wait while one of them is going, since it may leave some unused."""
    return TrialRefusal.IN_PROGRESS if left.live else TrialRefusal.NONE_LEFT


async def trial_status(db: AsyncSession, organization_id: UUID) -> dict:
    """The workspace's trial calls: used, left, one going, and the phones
    they can reach. Read without the lock (``trial_call_refusal`` decides)."""
    used = await trial_calls_used(db, organization_id)
    calls_left = max(CALL_TRIAL_LIMIT - used, 0)
    free = await free_calls_left(db, organization_id, datetime.now(UTC))
    # The same two checks as ``trial_call_refusal``, and whether what is left
    # pays for a call to each phone at its own rate, as POST /calls asks.
    fits = {
        p: fit
        for p in await proved_phones(db, organization_id)
        if in_sold_country(p)
        and (fit := await phone_call_fits(db, p, free)) is not None
    }
    # Only the phones a call still fits, while there is one.
    phones = [p for p, fit in fits.items() if fit] or list(fits)
    # With no phone yet there is no rate: only the seconds count.
    none_fits = not any(fits.values()) if fits else free.seconds < MIN_PHONE_SECONDS
    # Another free call (a browser conversation, a test run call) may hold what
    # is left: a trial call waits for its end too (``none_left``).
    held = free.live and none_fits
    used_up = (none_fits and not free.live) if fits else free.used_up
    if used_up or await has_paid(db, organization_id):
        calls_left = 0
    # A phone with no trial calls left never gets one, wait or not.
    open_phones = [
        p for p in phones if await _phone_trial_calls(db, p) < CALL_TRIAL_LIMIT
    ]
    return {
        "calls_used": used,
        "calls_left": calls_left,
        "in_progress": held or await _live_trial_calls(db, organization_id) > 0,
        "phones": phones,
        "retry_after_seconds": await undialed_wait(db, organization_id, open_phones),
    }


__all__ = [
    "CALL_TRIAL_LIMIT",
    "CALL_TRIAL_META",
    "TrialRefusal",
    "mark_dialed",
    "none_left",
    "trial_call_refusal",
    "trial_calls_used",
    "trial_status",
    "undialed_wait",
]
