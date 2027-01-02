"""What a workspace that never paid can try for free, once.

Calls: ``FREE_CALL_SECONDS`` in total over conversations from the browser
(``hailhq.core.browser_calls``), the calls of the signup test run
(``hailhq.core.welcome_calls``) and trial calls (``hailhq.core.call_trial``).
Time counts from the answer to the end; a call still going counts its whole
limit. The phone calls among them also share ``FREE_CALL_COST_LIMIT_MICROS``
at the listed rate for each phone, so a phone with a higher rate gets fewer
minutes. Read :func:`free_calls_left` under the workspace's
``org_lock`` and commit the new call row in the same transaction: two starts
at the same moment then never take the same seconds.

Emails: ``FREE_EMAIL_LIMIT`` over free browser conversations and the test
run. Texts have their own limits (``hailhq.core.sms_trial``), also for a
workspace that paid.

A workspace that ever paid (``hailhq.core.billing.has_paid``) gets none of
these: its calls and emails are billed as usual. A free call that is
going when the workspace pays ends as it started, free and within its limit.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from hailhq.core.call_allowance import cap_seconds, paid_minutes
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.carrier_routing import calls_allowed
from hailhq.core.db import key_lock
from hailhq.core.email_agent import may_have_reached_someone
from hailhq.core.handover import country_of
from hailhq.core.models import Call, Email, PhoneNumber, WelcomeCall
from hailhq.core.pool import CALL_POOL
from hailhq.core.schemas import (
    BROWSER,
    BROWSER_TRIAL_META,
    CALL_TRIAL_META,
    TERMINAL_CALL_STATUSES,
)
from hailhq.core.sms_trial import in_us_or_canada
from hailhq.core.voice_rates import call_minute_micros, worst_minute_micros
from hailhq.core.welcome_calls import SAMPLE_CALL_MAX_MINUTE_MICROS, SAMPLE_STEP_META
from sqlalchemy import String, cast, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "FREE_CALL_COST_LIMIT_MICROS",
    "FREE_CALL_SECONDS",
    "FREE_EMAIL_LIMIT",
    "MIN_PHONE_SECONDS",
    "SETUP_SECONDS",
    "FreeCallsLeft",
    "free_calls_left",
    "free_emails_lock",
    "free_emails_sent",
    "lines_over_cost",
    "minute_micros",
    "phone_call_fits",
    "seconds_used",
]

# Seconds of free calls per workspace, once.
FREE_CALL_SECONDS = 300
# The most a workspace's free phone calls add up to at the listed rates, once,
# in millionths of a US dollar. The first call always gets
# ``MIN_PHONE_SECONDS``.
FREE_CALL_COST_LIMIT_MICROS = 500_000
# Less than this left is no phone call.
MIN_PHONE_SECONDS = 60
# Emails per workspace, once.
FREE_EMAIL_LIMIT = 10
# A person joins a browser conversation within this. One nobody joined by
# then used nothing.
SETUP_SECONDS = 45


def _has(key: str):
    # The literal key: a bound one cannot match a partial index.
    return Call.metadata_.op("?")(literal_column(f"'{key}'"))


_IS_FREE = or_(
    (Call.transport == BROWSER)
    & Call.metadata_[BROWSER_TRIAL_META].as_boolean().is_(True),
    _has(CALL_TRIAL_META),
    _has(SAMPLE_STEP_META),
)


def seconds_used(call: Call, now: datetime) -> float:
    """What one free call used: from the answer to the end, at most its
    limit. A live one counts its whole limit, except a browser conversation
    nobody joined in time. A browser conversation the sweeper closed lost its
    agent, and its end is only the time of the sweep: it used nothing."""
    limit = call.max_duration_seconds or FREE_CALL_SECONDS
    browser = call.transport == BROWSER
    kept = (call.metadata_ or {}).get("browser_used_ms")
    if call.status not in TERMINAL_CALL_STATUSES:
        joining = call.requested_at > now - timedelta(seconds=SETUP_SECONDS)
        return 0 if browser and call.answered_at is None and not joining else limit
    if browser and kept is not None:  # rows from before the phone runner ran these
        return max(0, int(kept)) / 1000
    if browser and call.end_reason == CallEndReason.SWEEPER_TIMEOUT.value:
        return 0
    start = call.answered_at
    if start is None and call.status == "completed":
        start = call.started_at  # answered, with the signal missed
    if start is None:
        return 0
    return min(limit, max(0.0, ((call.ended_at or now) - start).total_seconds()))


def _minutes_billed(call: Call, used: float) -> int:
    """The minutes the carrier bills for a free phone call that used ``used``
    seconds. One that reached its limit may have run on for the goodbye."""
    limit = call.max_duration_seconds or FREE_CALL_SECONDS
    return paid_minutes(limit) if used >= limit else math.ceil(used / 60)


async def minute_micros(provider: str, from_e164: str, to_e164: str) -> int:
    """The most a minute from this line to this phone costs. With no known
    rate, the dearest one a free call may have. In the US and Canada a mobile
    and a landline cost the same, so the number's own prefix names the rate;
    elsewhere a line type the numbering plan cannot tell counts at its
    country's highest one."""
    read = call_minute_micros if in_us_or_canada(to_e164) else worst_minute_micros
    try:
        # A thread: the first read parses a large file.
        rate = await asyncio.to_thread(read, provider, from_e164, to_e164)
    except Exception:  # e.g. a missing rates file
        logger.warning("call rate unreadable for a free call", exc_info=True)
        rate = None
    return SAMPLE_CALL_MAX_MINUTE_MICROS if rate is None else rate


@dataclass(frozen=True)
class FreeCallsLeft:
    seconds: int
    # What the rate limit leaves its phone calls, below 0 when a first call
    # took more than all of it.
    micros: int
    # The dearest minute of the phone calls that used some, None before one.
    rate: int | None
    # A free call is going: what it does not use comes back.
    live: bool

    @property
    def used_up(self) -> bool:
        """No further phone call fits, and none can come back. Counts the
        dearest rate so far: :func:`phone_call_fits` answers for one phone."""
        return not self.live and (
            self.seconds < MIN_PHONE_SECONDS
            or (self.rate is not None and self.micros < self.rate)
        )

    def phone_seconds(
        self, rate_micros: int, *, at_most: int, keep_one: bool = False
    ) -> int:
        """The limit of a phone call at ``rate_micros`` a minute, 0 when none
        is left. ``keep_one`` leaves a minute for one more call after it,
        when there is more than one."""
        if self.seconds < MIN_PHONE_SECONDS:
            return 0
        minutes = max(0, self.micros) // max(1, rate_micros)
        if self.rate is None:
            minutes = max(1, minutes)
        if minutes < 1:
            return 0
        seconds = self.seconds
        if keep_one and minutes > 1 and seconds >= 2 * MIN_PHONE_SECONDS:
            minutes -= 1
            seconds -= MIN_PHONE_SECONDS
        affordable = cap_seconds(minutes)
        if self.rate is None:
            affordable = max(affordable, MIN_PHONE_SECONDS)
        return min(seconds, affordable, at_most)


async def free_calls_left(
    db: AsyncSession, organization_id: UUID, now: datetime
) -> FreeCallsLeft:
    """What is left of the workspace's free calls. Does not check that it
    never paid."""
    calls = (
        await db.scalars(
            select(Call)
            .where(Call.organization_id == organization_id, _IS_FREE)
            .execution_options(populate_existing=True)
        )
    ).all()
    seconds = 0.0
    micros = 0
    dearest: int | None = None
    live = False
    for call in calls:
        used = seconds_used(call, now)
        seconds += used
        going = call.status not in TERMINAL_CALL_STATUSES
        live = live or (going and used > 0)
        if call.transport == BROWSER or used <= 0:
            continue
        rate = await minute_micros(call.provider, call.from_e164, call.to_e164)
        dearest = max(dearest or 0, rate)
        micros += _minutes_billed(call, used) * rate
    return FreeCallsLeft(
        seconds=max(0, FREE_CALL_SECONDS - math.ceil(seconds)),
        micros=FREE_CALL_COST_LIMIT_MICROS - micros,
        rate=dearest,
        live=live,
    )


async def _line_rates(db: AsyncSession, phone: str) -> dict[UUID, int | None]:
    """What a minute to ``phone`` costs on each pool line. None for a line
    that must not place a free call to it: its carrier's rate is above
    ``SAMPLE_CALL_MAX_MINUTE_MICROS`` or not known (a line type the numbering
    plan cannot tell counts at its country's highest rate), or the carrier
    cannot call its country."""
    lines = (
        await db.execute(
            select(PhoneNumber.id, PhoneNumber.provider, PhoneNumber.e164).where(
                *CALL_POOL,
                PhoneNumber.provisioning_state == "active",
                PhoneNumber.capabilities.any("voice"),
            )
        )
    ).all()
    country = country_of(phone)
    rates: dict[UUID, int | None] = {}
    for line_id, provider, e164 in lines:
        try:
            allowed = country is not None and await calls_allowed(provider, country)
            cost = await asyncio.to_thread(worst_minute_micros, provider, e164, phone)
        except Exception:  # e.g. a missing rates file: Hail would pay blind
            logger.warning("call rate unreadable for a free call", exc_info=True)
            allowed, cost = False, None
        if not allowed or cost is None or cost > SAMPLE_CALL_MAX_MINUTE_MICROS:
            rates[line_id] = None
        else:
            rates[line_id] = await minute_micros(provider, e164, phone)
    return rates


async def lines_over_cost(
    db: AsyncSession, phone: str, *, left: FreeCallsLeft | None = None
) -> tuple[UUID, ...] | None:
    """The pool lines that must not place a free call to ``phone``
    (:func:`_line_rates`). None when every line is left out.

    With ``left``, also the lines too dear for what is left of the free calls,
    while another line can still place one: carriers' rates to one phone can
    differ many times over."""
    rates = await _line_rates(db, phone)
    out = [line for line, rate in rates.items() if rate is None]
    if rates and len(out) == len(rates):
        return None
    if left is not None:
        too_dear = [
            line
            for line, rate in rates.items()
            if rate is not None
            and not left.phone_seconds(rate, at_most=MIN_PHONE_SECONDS)
        ]
        if len(out) + len(too_dear) < len(rates):
            out += too_dear
    return tuple(out)


async def phone_call_fits(
    db: AsyncSession, phone: str, left: FreeCallsLeft
) -> bool | None:
    """Whether what is left pays for a call to ``phone`` on some pool line.
    None when every line is left out for its cost or country."""
    rates = await _line_rates(db, phone)
    usable = [rate for rate in rates.values() if rate is not None]
    if rates and not usable:
        return None
    # With no pool line there is no rate to check: only the seconds count.
    return left.phone_seconds(min(usable, default=0), at_most=MIN_PHONE_SECONDS) > 0


async def free_emails_lock(db: AsyncSession, organization_id: UUID) -> None:
    """Until the transaction ends, no other free email of the workspace is
    counted or sent."""
    await key_lock(db, f"free-emails:{organization_id}")


async def free_emails_sent(db: AsyncSession, organization_id: UUID) -> int:
    """Emails of the workspace's free browser conversations and test runs. A
    failed one counts when it may have gone out."""
    talks = (
        select(cast(Call.id, String))
        .where(
            Call.organization_id == organization_id,
            Call.transport == BROWSER,
            Call.metadata_[BROWSER_TRIAL_META].as_boolean().is_(True),
        )
        .scalar_subquery()
    )
    talked = await db.scalar(
        select(func.count(Email.id)).where(
            Email.organization_id == organization_id,
            Email.direction == "outbound",
            Email.metadata_["call_id"].astext.in_(talks),
            may_have_reached_someone(),
        )
    )
    runs = await db.scalar(
        select(func.count(WelcomeCall.id)).where(
            WelcomeCall.organization_id == organization_id,
            WelcomeCall.kind == "sample",
            WelcomeCall.email_status.in_(("sending", "sent", "failed")),
        )
    )
    return int(talked or 0) + int(runs or 0)
