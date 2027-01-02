"""How long a call may run on the organization's balance.

Hail charges a call after it ends, so the balance does not drop while the
call runs. Without a cap, a call that starts with 1 cent left runs to its
time limit (up to 60 minutes) and the carrier bills Hail for all of it.

So each billed phone call sets money aside (a ``call_balance_holds`` row)
when it starts: its price per minute, from hail-website's private rater,
times the minutes it may run. The next call sees the balance less every
live hold. A handover dial adds the second line's price and grows the hold.

Billing rounds carrier minutes up, so the cap is whole minutes less
``SAFETY_SECONDS`` for the goodbye the voicebot says when the cap fires.

A workspace's plan pays too (hailhq.core.plans). The quote says how many
plan minutes a call minute uses and what part of its price they pay
(``CallQuote``), and how many pay its per-call fee. The fee comes first:
from the plan when its minutes cover it. A call then runs on the plan
minutes left (the month's less what it used less every live call's plan
hold), paying only the rest of the price from the balance, then on the
balance alone. The hold keeps
both parts: ``cents`` from the balance and ``plan_minutes`` from the plan.
With no plan, or a quote without the plan fields, it is the balance alone.
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from math import ceil

from hailhq.core.billing import answers_from_documents, get_balance_cents
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.db import org_lock
from hailhq.core.internal_webhook import CallQuote, quote_call_price
from hailhq.core.models import Call, CallBalanceHold
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from sqlalchemy import bindparam, case, func, null, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Left for the goodbye after the cap fires, so the billed minutes still fit.
SAFETY_SECONDS = 10
# The handover rings before it is answered (the voicebot gives up after
# HANDOVER_RING_SECONDS = 30), after the agent speaks and the dial is set
# up; the call runs meanwhile. Two minutes cover both.
HANDOVER_RING_MINUTES = 2
# A handover shorter than this is refused: the pickup check and the goodbye
# would leave the two people almost no time.
HANDOVER_MIN_SECONDS = 60
# After pickup, both lines run before the handover limit starts: the
# voicebot checks the pickup (a call flow's press 1 prompt and key time,
# ANSWER_WAIT_SECONDS = 27, or listening for speech,
# HANDOVER_SILENCE_SECONDS = 15) and waits for the line to settle
# (HANDOVER_SETTLE_SECONDS = 10), plus a margin. A voicebot test keeps those
# within this.
HANDOVER_PICKUP_SECONDS = 40
# How long a hold outlives the call's planned end (a stuck call), and how
# long a billed call's hold waits for its usage row after the call ends.
HOLD_GRACE_SECONDS = 300
# A billed call whose usage row the rater never prices stops holding this
# long after hold_until: the age at which _PRUNE_SQL deletes the hold.
UNPRICED_HOLD_DAYS = 1


def round_up_tenth(cents: Decimal) -> Decimal:
    """Round up to the tenth of a cent the hold column keeps."""
    return Decimal(math.ceil(cents * 10)) / 10


def minutes_affordable(
    available_cents: Decimal, cents_per_minute: Decimal, cents_per_call: Decimal
) -> int:
    """Whole minutes ``available_cents`` pays for, after the per-call fee,
    such that the hold ``hold()`` stores (fee + minutes, rounded up to a
    tenth) still fits. ``cents_per_minute`` is above 0 (quote_call_price
    refuses anything else)."""
    available = Decimal(math.floor(available_cents * 10)) / 10
    if available <= cents_per_call:
        return 0
    minutes = math.floor((available - cents_per_call) / cents_per_minute)
    while minutes > 0 and (
        round_up_tenth(cents_per_call + cents_per_minute * minutes) > available
    ):
        minutes -= 1
    return minutes


def _floor_tenth(cents: Decimal) -> Decimal:
    return Decimal(math.floor(cents * 10)) / 10


def plan_split(
    available_cents: Decimal,
    plan_minutes: Decimal,
    quote: CallQuote,
    fee: Decimal,
) -> tuple[int, int]:
    """Whole minutes a call may run on ``plan_minutes`` (plan minutes left)
    and ``available_cents`` together, and how many of them the plan pays.
    The balance pays ``fee`` once, ``cents_per_minute -
    plan_cents_per_minute`` for each plan-paid minute, and the full price
    after them; ``hold_parts`` stores what this allows."""
    weight = quote.plan_minutes_per_minute
    per_minute = quote.cents_per_minute
    on_plan = int(plan_minutes // weight) if weight > 0 and plan_minutes > 0 else 0
    if on_plan == 0:
        return minutes_affordable(available_cents, per_minute, fee), 0
    rest_price = per_minute - quote.plan_cents_per_minute
    if rest_price > 0:
        covered = min(on_plan, minutes_affordable(available_cents, rest_price, fee))
    elif fee == 0 or round_up_tenth(fee) <= _floor_tenth(available_cents):
        covered = on_plan
    else:
        covered = 0
    if covered < on_plan:
        return covered, covered
    after = minutes_affordable(available_cents, per_minute, fee + rest_price * on_plan)
    return on_plan + after, on_plan


def fees_from_plan(
    plan_minutes: Decimal, fees: list[tuple[Decimal, Decimal]]
) -> tuple[Decimal, Decimal, Decimal]:
    """Pay per-call fees from the plan, in order, while the plan minutes left
    cover each one. ``fees`` holds ``(cents, plan minutes)`` per fee (a
    quote's ``cents_per_call`` and ``plan_minutes_per_call``). Returns the
    cents the plan pays, the plan minutes left, and the plan minutes the fees
    use. A fee the plan cannot cover stays with the balance. hail-website's
    rater charges the fee to the plan the same way, from the month's minutes
    left."""
    paid = used = Decimal(0)
    for cents, need in fees:
        if cents > 0 and need > 0 and plan_minutes - used >= need:
            paid += cents
            used += need
    return paid, plan_minutes - used, used


def hold_parts(
    quote: CallQuote, fee: Decimal, billed: int, on_plan: int
) -> tuple[Decimal, Decimal]:
    """What ``billed`` minutes set aside, the first ``on_plan`` of them paid
    by the plan: ``(cents from the balance, plan minutes)``."""
    paid = min(billed, on_plan)
    rest_price = quote.cents_per_minute - quote.plan_cents_per_minute
    cents = fee + rest_price * paid + quote.cents_per_minute * (billed - paid)
    return cents, quote.plan_minutes_per_minute * paid


def shorter_limit(a: int, b: int) -> int:
    """The shorter of two call limits. A limit of 0 or less is not given:
    the other one applies. Never 0: every call has a time limit, so with
    neither given, the default one."""
    given = [limit for limit in (a, b) if limit > 0]
    return min(given) if given else default_call_limit_seconds()


def cap_seconds(minutes: int, extra: int = 0) -> int:
    """The time limit that ``minutes`` paid minutes allow, less the goodbye
    and ``extra`` seconds billed outside the limit (0 when none left)."""
    return max(0, minutes * 60 - SAFETY_SECONDS - extra) if minutes > 0 else 0


def paid_minutes(seconds: int, extra: int = 0) -> int:
    """The billed minutes of a call limited to ``seconds``: the goodbye
    after the limit and ``extra`` seconds outside it can add one."""
    return math.ceil((seconds + SAFETY_SECONDS + extra) / 60)


def hold_until(now: datetime, seconds: int) -> datetime:
    """When a hold for a call that may run ``seconds`` more stops counting."""
    return now + timedelta(seconds=seconds + SAFETY_SECONDS + HOLD_GRACE_SECONDS)


# What each hold counts:
# - a live call: the full hold, until hold_until (a stuck call stops there);
# - a call that ended billable (the voicebot bills a call that was answered
#   or completed) whose usage row is not priced yet: what it really cost, at
#   most the hold. That is the highest price per minute held for it times
#   its billed minutes, plus its fees; each handover dial adds a minute and
#   a fee (it may have billed the second line), and one more minute covers
#   carrier legs billed a little longer than the voicebot measured. With no
#   price stored (a handover ran at a price Hail could not get), the full
#   hold (LEAST skips the NULL). The rater writes the debit and stamps
#   priced_at in one transaction, and stamps a 0-cent row with no debit.
#   A row it never prices stops counting UNPRICED_HOLD_DAYS after
#   hold_until;
# - a call that ended billable with no usage row: the full hold, within the
#   grace. The voicebot writes the row with the final status, so a call
#   still without one (0 ms, or closed by another writer) is not billed;
# - anything else (unbilled, priced): nothing.
# A call in a final status with no end time counts from its last update.
# A voice ref is the call id, plus an optional ':<suffix>' (the rater
# parses it the same way); usage_events_voice_ref_idx serves the match.
# The plan minutes a hold counts follow the same branches, except that an
# ended, unpriced call counts all of them (the rater settles them).
_HELD_TEMPLATE = """
    SELECT COALESCE(SUM(
      CASE
        WHEN c.ended_at IS NULL AND c.status NOT IN :terminal THEN
          CASE WHEN h.hold_until > :now THEN h.{col} ELSE 0 END
        WHEN NOT (c.answered_at IS NOT NULL OR c.status = 'completed') THEN 0
        WHEN u.unpriced THEN
          CASE WHEN h.hold_until > :unpriced_until THEN {unpriced} ELSE 0 END
        WHEN u.unpriced IS NULL
          AND h.hold_until > :now
          AND COALESCE(c.ended_at, c.updated_at) > :debit_window THEN h.{col}
        ELSE 0
      END
    ), 0)
    FROM call_balance_holds h
    JOIN calls c ON c.id = h.call_id
    CROSS JOIN LATERAL (
      SELECT bool_or(u.priced_at IS NULL) AS unpriced,
             SUM(u.units) FILTER (WHERE u.priced_at IS NULL) AS ms
      FROM usage_events u
      WHERE u.organization_id = :org
        AND u.channel = 'voice'
        AND split_part(u.ref, ':', 1) = c.id::text
    ) u
    WHERE c.organization_id = :org
      AND h.call_id IS DISTINCT FROM :exclude
      -- No branch counts a hold this old; skip its usage lookup.
      AND h.hold_until > :unpriced_until
"""
_HELD_QUERY = _HELD_TEMPLATE.format(
    col="cents",
    unpriced="""LEAST(
            h.cents,
            h.cents_per_minute * (CEIL(u.ms / 60000.0) + 1 + h.dials)
              + h.cents_per_call * (1 + h.dials)
          )""",
)
_HELD_PLAN_QUERY = (
    _HELD_TEMPLATE.format(col="plan_minutes", unpriced="h.plan_minutes")
    + "      AND h.plan_minutes > 0\n"
)
_HELD_SQL = text(_HELD_QUERY).bindparams(bindparam("terminal", expanding=True))

# The ledger and the holds in one statement, so both come from the same
# snapshot: a debit the rater commits between two reads (it takes no org
# lock) would otherwise be counted in neither.
_AVAILABLE_SQL = text(
    "SELECT (SELECT COALESCE(SUM(amount_cents), 0) FROM account_credits"
    " WHERE organization_id = :org) - (" + _HELD_QUERY + ")"
).bindparams(bindparam("terminal", expanding=True))


# The plan minutes left this month: included less used less every live
# call's plan hold, in one statement, so a rater commit (it raises
# used_minutes and stamps the usage priced together) is counted once. NULL
# when the plan is off or no month covers now.
_PLAN_LEFT_SQL = text(
    "SELECT a.included_minutes - a.used_minutes - (" + _HELD_PLAN_QUERY + """)
    FROM plan_allowances a
    JOIN organization_plans p ON p.id = a.plan_id
    WHERE a.organization_id = :org
      AND a.period_start <= :now AND a.period_end > :now
      AND a.period_start < p.current_period_end
      AND p.ended_at IS NULL AND p.status = 'active'
    ORDER BY a.period_start DESC
    LIMIT 1
    """
).bindparams(bindparam("terminal", expanding=True))


def _held_params(
    organization_id: uuid.UUID, exclude: uuid.UUID | None, now: datetime
) -> dict:
    return {
        "org": organization_id,
        "exclude": exclude,
        "now": now,
        "debit_window": now - timedelta(seconds=HOLD_GRACE_SECONDS),
        "unpriced_until": now - timedelta(days=UNPRICED_HOLD_DAYS),
        "terminal": sorted(TERMINAL_CALL_STATUSES),
    }


async def held_cents(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    exclude: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Decimal:
    """What the organization's live calls have set aside, in cents."""
    now = now or datetime.now(UTC)
    result = await db.execute(_HELD_SQL, _held_params(organization_id, exclude, now))
    return Decimal(result.scalar_one())


async def available_cents(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    exclude: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Decimal:
    """The balance less every live call's hold, read in one statement. Take
    ``org_lock`` first, so two calls starting at once do not both spend the
    same money."""
    now = now or datetime.now(UTC)
    result = await db.execute(
        _AVAILABLE_SQL, _held_params(organization_id, exclude, now)
    )
    return Decimal(result.scalar_one())


async def plan_minutes_left(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    exclude: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Decimal:
    """The plan minutes the workspace's live calls have not set aside yet
    this month (0 with no plan). Take ``org_lock`` first, as for
    ``available_cents``."""
    now = now or datetime.now(UTC)
    left = (
        await db.execute(_PLAN_LEFT_SQL, _held_params(organization_id, exclude, now))
    ).scalar_one_or_none()
    return max(Decimal(left or 0), Decimal(0))


async def hold(
    db: AsyncSession,
    call_id: uuid.UUID,
    cents: Decimal,
    until: datetime,
    *,
    cents_per_minute: Decimal | None,
    cents_per_call: Decimal | None,
    dial: bool = False,
    plan_minutes: Decimal = Decimal(0),
) -> None:
    """Set aside ``cents`` for a call until ``until``, or grow its hold to
    at least that: a hold never shrinks, even when two handovers race. The
    column keeps tenths of a cent, so the amount is rounded up. The prices
    (the highest held for the call is kept) set what the hold counts once
    the call ends (_HELD_SQL). None means a price Hail does not know: the
    full hold counts, and the prices stay None from then on. ``dial``
    counts one more approved handover dial. ``plan_minutes`` sets aside
    plan minutes the same way (only grows). Also deletes up to 100 holds a
    day past their end, skipping rows another transaction has locked, so no
    call waits on another's cleanup."""
    await db.execute(_PRUNE_SQL, {"days": UNPRICED_HOLD_DAYS})
    stmt = insert(CallBalanceHold).values(
        call_id=call_id,
        cents=round_up_tenth(cents),
        hold_until=until,
        cents_per_minute=cents_per_minute,
        cents_per_call=cents_per_call,
        dials=1 if dial else 0,
        plan_minutes=plan_minutes,
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[CallBalanceHold.call_id],
            set_={
                "cents": func.greatest(CallBalanceHold.cents, stmt.excluded.cents),
                "hold_until": func.greatest(
                    CallBalanceHold.hold_until, stmt.excluded.hold_until
                ),
                "cents_per_minute": _kept_price(
                    CallBalanceHold.cents_per_minute, stmt.excluded.cents_per_minute
                ),
                "cents_per_call": _kept_price(
                    CallBalanceHold.cents_per_call, stmt.excluded.cents_per_call
                ),
                "dials": CallBalanceHold.dials + stmt.excluded.dials,
                "plan_minutes": func.greatest(
                    CallBalanceHold.plan_minutes, stmt.excluded.plan_minutes
                ),
            },
        )
    )


async def fit_to_funds(
    db: AsyncSession, organization_id: uuid.UUID, quote: CallQuote, limit: int
) -> tuple[int, tuple[Decimal, datetime, Decimal, Decimal, Decimal]] | None:
    """The time limit a new call may have on the plan minutes and the
    balance together, at most ``limit``, and the hold that sets both aside
    (cents, until, the price per minute and per call, plan minutes). None
    when they do not pay for one minute. Takes the org lock: commit the call
    row and its hold in the same transaction."""
    per_minute, per_call = quote.cents_per_minute, quote.cents_per_call
    await org_lock(db, organization_id)
    now = datetime.now(timezone.utc)
    plan_left = (
        await plan_minutes_left(db, organization_id, now=now)
        if quote.plan_minutes_per_minute > 0 or quote.plan_minutes_per_call > 0
        else Decimal(0)
    )
    # The per-call fee first: from the plan when its minutes cover it.
    fee_paid, plan_left, fee_plan = fees_from_plan(
        plan_left, [(per_call, quote.plan_minutes_per_call)]
    )
    fee = per_call - fee_paid
    minutes, on_plan = plan_split(
        await available_cents(db, organization_id, now=now), plan_left, quote, fee
    )
    if minutes < 1:
        return None
    seconds = shorter_limit(limit, cap_seconds(minutes))
    cents, plan = hold_parts(quote, fee, paid_minutes(seconds), on_plan)
    until = hold_until(now, seconds)
    return seconds, (cents, until, per_minute, per_call, plan + fee_plan)


def _kept_price(old, new):
    """The higher price, or NULL once either is unknown (GREATEST would skip
    the NULL)."""
    return case(
        (or_(old.is_(None), new.is_(None)), null()), else_=func.greatest(old, new)
    )


async def forget_price(db: AsyncSession, call_id: uuid.UUID, until: datetime) -> None:
    """Mark the call's hold as run at an unknown price (a handover whose
    quote failed), so the full hold counts after the call ends, and count
    the approved dial, so a later handover's hold covers it. A call that
    holds nothing (inbound, or started at an unknown price) gets a 0-cent
    row, so a later priced handover keeps the prices unknown and counts
    this dial too. ``until`` is when the handover can end at the latest: the
    call runs on past its own limit, so its hold must keep counting."""
    await hold(
        db,
        call_id,
        Decimal(0),
        until,
        cents_per_minute=None,
        cents_per_call=None,
        dial=True,
    )


async def handover_dials(db: AsyncSession, call_id: uuid.UUID) -> int:
    """How many handover dials were approved for the call so far."""
    dials = (
        await db.execute(
            select(CallBalanceHold.dials).where(CallBalanceHold.call_id == call_id)
        )
    ).scalar_one_or_none()
    return dials or 0


_PRUNE_SQL = text("""
    DELETE FROM call_balance_holds
    WHERE call_id IN (
      SELECT call_id FROM call_balance_holds
      WHERE hold_until < now() - make_interval(days => :days)
      LIMIT 100
      FOR UPDATE SKIP LOCKED
    )
""")


async def dial_cap(
    db: AsyncSession,
    call: Call,
    to_e164: str,
    hail_number: str | None,
    *,
    limit: int,
) -> int | None:
    """One second line's time limit from the balance (0: not one minute),
    and the call's hold grown to cover it. Used for an agent's handover dial
    and for each target of a call flow forward ring: each call counts one
    dial, so a ring of N targets holds N dials. ``limit`` is the most the
    second line may run once answered (``handover_limit``). The time already
    talked and the ring are priced as the call alone; the second line as
    both lines plus the agent. The hold never shrinks: if nobody answers,
    the call runs on under its own limit. When the price is unknown, None:
    ``limit`` applies, nothing more is held, and the call's full hold counts
    after it ends; or 0 when the balance is 0 or below, since plan minutes
    cannot be set aside without a price. Commits."""
    caller = call.from_e164 if call.direction == "inbound" else hail_number
    main = {
        "direction": call.direction,
        "carrier": call.provider,
        "number_e164": call.to_e164 or "",
        "caller_e164": caller or "",
    }
    second = {
        "direction": "outbound",
        "carrier": call.provider,
        "number_e164": to_e164,
        "caller_e164": hail_number or "",
    }
    org = str(call.organization_id)
    documents = answers_from_documents(call.metadata_)
    alone, both = await asyncio.gather(
        quote_call_price(org, [main], documents=documents),
        quote_call_price(org, [main, second], documents=documents),
    )
    if alone is None or both is None:
        # The second line's own limit, nothing more held: a slow price
        # check must not cut off callers who have the credit. The second
        # line's price is unknown, so the call's full hold counts after it
        # ends.
        if await get_balance_cents(db, call.organization_id) <= 0:
            logger.warning("dial price unknown for call %s; no credits", call.id)
            return 0
        logger.warning("dial price unknown for call %s; dial limit", call.id)
        # Under the lock, like the priced path, so a handover racing this one
        # reads this dial.
        await org_lock(db, call.organization_id)
        # The call can now run until the handover limit ends: keep its hold
        # counting until then.
        await forget_price(
            db,
            call.id,
            hold_until(
                datetime.now(timezone.utc),
                (HANDOVER_RING_MINUTES * 60) + HANDOVER_PICKUP_SECONDS + limit,
            ),
        )
        await db.commit()
        return None
    per_minute, per_call = both.cents_per_minute, both.cents_per_call
    await org_lock(db, call.organization_id)
    # Read under the lock: each earlier approved dial is counted, even one
    # whose result the voicebot has not posted yet.
    tries = await handover_dials(db, call.id)
    now = datetime.now(timezone.utc)
    since = call.answered_at or call.started_at or call.requested_at
    used = ceil(max(0.0, (now - since).total_seconds()) / 60)
    # Each earlier handover dial may have billed the second line: up to a
    # minute (it picked up and failed the pickup check) and its per-call fee.
    # Counted for every dial: Hail cannot tell which ones picked up, so it
    # holds more.
    talked = used + HANDOVER_RING_MINUTES
    # The workspace's plan pays first (hailhq.core.call_allowance): the time
    # talked and the ring at the call's own plan share, then the handover.
    plan_left = (
        await plan_minutes_left(db, call.organization_id, exclude=call.id, now=now)
        if both.plan_minutes_per_minute > 0
        or alone.plan_minutes_per_minute > 0
        or both.plan_minutes_per_call > 0
        or alone.plan_minutes_per_call > 0
        else Decimal(0)
    )
    # The per-call fees first, as at call start: the call's own, then this
    # dial's and each earlier dial's, from the plan while its minutes cover
    # them. One by one, so the call keeps a fee the plan paid at start.
    dial_fee = per_call - alone.cents_per_call
    # Fee shares add up across lines (CallQuote), so the dial's is the rest.
    dial_fee_plan = max(
        Decimal(0), both.plan_minutes_per_call - alone.plan_minutes_per_call
    )
    fee_paid, plan_left, fee_plan = fees_from_plan(
        plan_left,
        [(alone.cents_per_call, alone.plan_minutes_per_call)]
        + [(dial_fee, dial_fee_plan)] * (tries + 1),
    )
    talked_on_plan = (
        min(talked, int(plan_left // alone.plan_minutes_per_minute))
        if alone.plan_minutes_per_minute > 0
        else 0
    )
    plan_left -= alone.plan_minutes_per_minute * talked_on_plan
    spent = (
        alone.cents_per_minute * talked
        - alone.plan_cents_per_minute * talked_on_plan
        + (per_minute - alone.cents_per_minute + per_call - alone.cents_per_call)
        * tries
        + per_call
        - fee_paid
    )
    available = await available_cents(
        db, call.organization_id, exclude=call.id, now=now
    )
    # spent goes in as the fee, so the check rounds the same sum hold() stores.
    affordable, on_plan = plan_split(available, plan_left, both, spent)
    # Both lines run from pickup; the limit starts after the pickup check.
    seconds = min(cap_seconds(affordable, HANDOVER_PICKUP_SECONDS), limit)
    if seconds < HANDOVER_MIN_SECONDS:
        seconds = 0
    if seconds > 0:
        # Hold only the minutes the handover can use.
        minutes = paid_minutes(seconds, HANDOVER_PICKUP_SECONDS)
        cents, plan = hold_parts(both, spent, minutes, on_plan)
        await hold(
            db,
            call.id,
            cents,
            hold_until(
                now, (HANDOVER_RING_MINUTES * 60) + HANDOVER_PICKUP_SECONDS + seconds
            ),
            cents_per_minute=per_minute,
            cents_per_call=per_call,
            dial=True,
            plan_minutes=alone.plan_minutes_per_minute * talked_on_plan
            + plan
            + fee_plan,
        )
    await db.commit()
    return seconds
