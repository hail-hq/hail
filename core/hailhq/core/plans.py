"""Subscription plans: what a workspace's plan includes and lets through.

The billing site owns Stripe and writes ``organization_plans`` (one row per
subscription) and ``plan_allowances`` (one row per plan month, with what it
includes and what it used). hail reads them, and stores amounts only, never
prices. Spec: docs/superpowers/specs/2026-11-25-subscription-plans-design.md.

A plan is on only while its open row's ``status`` is ``active``: a failed
payment (``past_due``) turns plan use and plan features off at once.

Self-host: with billing off (no billing site configured), every feature is
allowed and no plan row exists.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, Literal, NamedTuple

from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.carrier_routing import PBX
from hailhq.core.config import settings
from hailhq.core.db import org_lock
from hailhq.core.handover import ANSWERED_HANDOVER_SQL, HANDOVER_BACKSTOP_SECONDS
from hailhq.core.internal_webhook import quotes_enabled
from hailhq.core.models import (
    AccountCredit,
    OrganizationPlan,
    PhoneNumber,
    PlanAllowance,
)
from hailhq.core.phone_checks import CHECK_CALL_KEYS
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from hailhq.core.welcome_calls import WELCOME_CALL_META
from sqlalchemy import (
    Text,
    and_,
    bindparam,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "CALLS_PER_CALLER",
    "CONCURRENT_CALLS",
    "CONNECTED_TOOLS",
    "EMAIL_INBOXES",
    "FEATURE_TIERS",
    "OVER_PLAN_REF_SUFFIX",
    "PAY_AS_YOU_GO_CONCURRENT_CALLS",
    "PLAN_NUMBER_SOURCE",
    "CallLimit",
    "Feature",
    "PlanUse",
    "active_plan",
    "billing_enabled",
    "call_limit",
    "call_limit_reached",
    "connected_tool_limit",
    "current_allowance",
    "email_inbox_limit",
    "live_phone_calls",
    "plan_allows",
    "plan_covers",
    "plan_number_cap_cents",
    "plan_number_cents",
]

Feature = Literal["porting", "connected_phone_systems", "integrations"]
PlanUse = Literal["call", "text", "email"]

# The tiers that include each paid feature. A new feature is one entry here.
FEATURE_TIERS: Final[dict[str, frozenset[str]]] = {
    "porting": frozenset({"pro", "business", "enterprise"}),
    "connected_phone_systems": frozenset({"business", "enterprise"}),
    "integrations": frozenset({"pro", "business", "enterprise"}),
}

# The most email inboxes a workspace can create, across all its email domains,
# by tier; "pay_as_you_go" is a workspace with no plan on. The address itself
# and its own name do not count. A downgrade keeps the email inboxes it has and
# only stops new ones while over the limit. Internal: never in docs or copy.
EMAIL_INBOXES: Final[dict[str, int]] = {
    "pay_as_you_go": 3,
    "pro": 25,
    "business": 250,
    "enterprise": 250,
}

# The most tools (help desk, CRM, calendar) a workspace can connect, by tier;
# None is no limit. Pay as you go connects none (FEATURE_TIERS["integrations"]).
# A reconnect to a tool already connected is not a new one. A downgrade keeps
# the connections it has (their tools keep working) and only stops new ones
# while over the limit. Internal: never in docs or copy.
CONNECTED_TOOLS: Final[dict[str, int | None]] = {
    "pro": 5,
    "business": None,
    "enterprise": None,
}

# The most live phone calls (in and out) a workspace can have at once, by
# tier. A workspace with no plan on is pay as you go. Enterprise is the
# default when staff leave ``organization_plans.concurrent_calls`` empty.
# The billing site shows the same values (lib/plan-allowances.ts).
CONCURRENT_CALLS: Final[dict[str, int]] = {
    "pro": 10,
    "business": 25,
    "enterprise": 25,
}
PAY_AS_YOU_GO_CONCURRENT_CALLS: Final = 2
# The most live calls in one workspace from one caller, so one caller alone
# never takes every place of the workspace's limit.
CALLS_PER_CALLER: Final = 2


class CallLimit(NamedTuple):
    """A limit a new call would pass: how many live calls it allows, and the
    ``end_reason`` of a call in that it refuses."""

    limit: int
    reason: CallEndReason


# account_credits.source of a number fee the plan pays (kind = 'plan'). The
# billing site's raters write usage rows with source 'plan' (spec).
PLAN_NUMBER_SOURCE: Final = "plan.monthly_fee"
# A number's monthly fee above the plan's per-number cap is a debit with the
# month's fee ref plus this; the plan row takes the fee ref itself, so the
# billing site's renewal rater sees the month as billed.
OVER_PLAN_REF_SUFFIX: Final = ":over_plan"


def billing_enabled() -> bool:
    """True when the billing site prices usage (Hail's cloud). Self-host:
    False, so plan gates allow everything."""
    return quotes_enabled()


def _on():
    return (OrganizationPlan.ended_at.is_(None), OrganizationPlan.status == "active")


async def active_plan(
    db: AsyncSession, organization_id: uuid.UUID
) -> OrganizationPlan | None:
    """The workspace's plan while it is on, else None."""
    return (
        await db.execute(
            select(OrganizationPlan).where(
                OrganizationPlan.organization_id == organization_id, *_on()
            )
        )
    ).scalar_one_or_none()


async def current_allowance(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    now: datetime | None = None,
    for_update: bool = False,
) -> PlanAllowance | None:
    """The plan month covering ``now`` while the plan is on, else None.
    ``for_update`` locks the row (a writer that raises a used amount)."""
    now = now or datetime.now(UTC)
    stmt = (
        select(PlanAllowance)
        .join(OrganizationPlan, OrganizationPlan.id == PlanAllowance.plan_id)
        .where(
            PlanAllowance.organization_id == organization_id,
            PlanAllowance.period_start <= now,
            PlanAllowance.period_end > now,
            # Only a month inside the plan's current period counts, the
            # same rule the billing site's raters use.
            PlanAllowance.period_start < OrganizationPlan.current_period_end,
            *_on(),
        )
        .order_by(PlanAllowance.period_start.desc())
        .limit(1)
    )
    if for_update:
        stmt = stmt.with_for_update(of=PlanAllowance)
    return (await db.execute(stmt)).scalar_one_or_none()


def _covers(row: PlanAllowance, use: PlanUse, country: str | None) -> bool:
    if use == "call":
        return Decimal(row.used_minutes) < Decimal(row.included_minutes)
    if use == "text":
        return (
            country is not None
            and country.upper() in (row.text_countries or [])
            and row.used_texts < row.included_texts
        )
    return row.used_emails < row.included_emails


async def plan_covers(
    db: AsyncSession,
    organization_id: uuid.UUID,
    use: PlanUse,
    *,
    country: str | None = None,
    now: datetime | None = None,
) -> bool:
    """True when the plan is on and this month still includes ``use``: call
    minutes, texts to ``country`` (only the month's ``text_countries``), or
    emails. The raters raise the used amounts on a schedule, so this reads
    them a few minutes late; a small overrun is paid from credits."""
    row = await current_allowance(db, organization_id, now=now)
    return row is not None and _covers(row, use, country)


async def plan_allows(
    db: AsyncSession, organization_id: uuid.UUID, feature: Feature
) -> bool:
    """True when the workspace's plan includes ``feature`` (FEATURE_TIERS),
    or when billing is off (self-host)."""
    if not billing_enabled():
        return True
    plan = await active_plan(db, organization_id)
    return plan is not None and plan.tier in FEATURE_TIERS[feature]


async def email_inbox_limit(db: AsyncSession, organization_id: uuid.UUID) -> int | None:
    """The most email inboxes the workspace can have (EMAIL_INBOXES): its
    plan's tier, else pay as you go. None when billing is off (self-host): no
    limit."""
    if not billing_enabled():
        return None
    plan = await active_plan(db, organization_id)
    return EMAIL_INBOXES[plan.tier if plan is not None else "pay_as_you_go"]


async def connected_tool_limit(
    db: AsyncSession, organization_id: uuid.UUID
) -> int | None:
    """The most tools the workspace can connect (CONNECTED_TOOLS), by its
    plan's tier. None when there is no limit: an unlimited tier, or billing
    off (self-host). A workspace without a plan that includes integrations
    is refused by ``plan_allows`` first, so it also gets None here."""
    if not billing_enabled():
        return None
    plan = await active_plan(db, organization_id)
    if plan is None:
        return None
    return CONNECTED_TOOLS[plan.tier]


async def plan_number_cents(
    db: AsyncSession,
    organization_id: uuid.UUID,
    monthly_cents: int,
    number_id: uuid.UUID | None = None,
    *,
    waiting: int = 0,
    promised: bool = False,
    now: datetime | None = None,
) -> int:
    """Whole cents the plan pays toward ``monthly_cents``, one month's fee
    of a number: ``plan_number_cap_cents``, at most the fee."""
    cap = await plan_number_cap_cents(
        db, organization_id, number_id, waiting=waiting, promised=promised, now=now
    )
    return max(0, min(monthly_cents, cap))


async def plan_number_cap_cents(
    db: AsyncSession,
    organization_id: uuid.UUID,
    number_id: uuid.UUID | None = None,
    *,
    waiting: int = 0,
    promised: bool = False,
    now: datetime | None = None,
) -> int:
    """The most whole cents the plan pays toward one month's fee of a
    number. The plan pays the fees of the workspace's ``included_numbers`` oldest
    numbers with a monthly fee (not pool or connected numbers; active or
    being ordered; ranked by ``(created_at, id)``), up to
    ``number_fee_cap_cents`` each, while the plan is on. A number the plan
    already paid this calendar month keeps its place until the month ends
    and counts against every other number, whatever its rank, even once
    released (failed orders never count).
    ``number_id=None`` asks for a number about to be ordered (the
    newest). ``waiting``: numbers not ordered yet that come before it.
    ``promised``: an included number is set aside for this one
    (``verification_hold.PLAN_PART``), so only what the plan paid this month
    counts against it, not an older number paid from credits. 0 when the plan
    does not pay. The billing site's renewal rater
    uses the same rule each month. Take ``org_lock`` first, so two orders
    do not both take the last included number."""
    row = await current_allowance(db, organization_id, now=now)
    if row is None or row.included_numbers <= 0:
        return 0
    now = now or datetime.now(UTC)
    held = [
        PhoneNumber.is_pool.is_(False),
        PhoneNumber.provider != PBX,
        PhoneNumber.provisioning_state.in_(("active", "pending")),
    ]
    others = [PhoneNumber.organization_id == organization_id]
    if number_id is not None:
        me = await db.get(PhoneNumber, number_id)
        if me is None or me.organization_id != organization_id:
            return 0
        others.append(PhoneNumber.id != number_id)
        # Held numbers count only when ranked before it; one the plan paid
        # this month counts whatever its rank.
        held.append(
            tuple_(PhoneNumber.created_at, PhoneNumber.id)
            < tuple_(literal(me.created_at), literal(me.id))
        )
    # A number the plan already paid this calendar month keeps its place
    # until the month ends, even once released: a release and a new
    # purchase never get a second included first month. Same ref format as
    # hailhq.core.billing.monthly_fee_ref.
    fee_ref = (
        literal(f"monthly_fee:{organization_id}:")
        + cast(PhoneNumber.id, Text)
        + literal(f":dedicated_number:{now:%Y-%m}")
    )
    # And so does one being ordered that an included number was promised to.
    promised_order = and_(
        PhoneNumber.provisioning_state == "pending",
        PhoneNumber.provisioning_metadata.has_key("plan_promised"),
    )
    paid_this_month = and_(
        # A failed order was never paid.
        PhoneNumber.provisioning_state != "failed",
        exists().where(
            AccountCredit.organization_id == organization_id,
            AccountCredit.kind == "plan",
            AccountCredit.ref == fee_ref,
        ),
    )
    older = (
        await db.execute(
            select(func.count())
            .select_from(PhoneNumber)
            .where(
                *others,
                or_(
                    paid_this_month,
                    promised_order,
                    *([] if promised else [and_(*held)]),
                ),
            )
        )
    ).scalar_one()
    if older + waiting >= row.included_numbers:
        return 0
    return max(0, int(Decimal(row.number_fee_cap_cents)))


# A phone call that is not over and not past the reconciler's bound: past it,
# the call cannot still be running (hailhq.core.reconcile.sweep_stale_calls),
# so a row the sweep has not closed yet never holds a place.
_LIVE_PHONE_CALLS_SQL = text(f"""
    SELECT count(*) FROM calls c
     WHERE c.organization_id = :org
       AND c.transport = 'phone'
       -- A check call (phone system ownership, phone code) is Hail's own.
       AND NOT jsonb_exists_any(c.metadata, CAST(:check_keys AS text[]))
       AND (CAST(:caller AS text) IS NULL
            OR (c.direction = 'inbound' AND c.from_e164 = :caller))
       AND c.status NOT IN :terminal_statuses
       AND now() <= COALESCE(c.started_at, c.requested_at)
                    + make_interval(secs => :backstop_s)
       AND (
         now() <= COALESCE(c.started_at, c.requested_at)
                  + make_interval(secs => (
                      COALESCE(c.max_duration_seconds, :backstop_s) + :grace_s
                    )::int)
         OR {ANSWERED_HANDOVER_SQL}
       )
    """).bindparams(bindparam("terminal_statuses", expanding=True))


async def live_phone_calls(
    db: AsyncSession, organization_id: uuid.UUID, *, caller: str | None = None
) -> int:
    """The workspace's phone calls in progress, in and out (queued to
    answered), or only the calls in from ``caller``. Browser test calls and
    check calls (phone system ownership, phone code) and Hail's welcome call
    do not count."""
    return (
        await db.execute(
            _LIVE_PHONE_CALLS_SQL,
            {
                "org": organization_id,
                "caller": caller,
                # Hail's welcome call is Hail's own too: a new user's first
                # test call is never refused because Hail is calling them.
                "check_keys": [*CHECK_CALL_KEYS, WELCOME_CALL_META],
                "terminal_statuses": list(TERMINAL_CALL_STATUSES),
                "backstop_s": HANDOVER_BACKSTOP_SECONDS,
                "grace_s": settings.hail_pool_release_grace_seconds,
            },
        )
    ).scalar_one()


async def call_limit(db: AsyncSession, organization_id: uuid.UUID) -> int | None:
    """The most live phone calls the workspace can have at once: the plan's
    own number (staff, on a contract), else its tier's (CONCURRENT_CALLS),
    else pay as you go. None when billing is off (self-host): no limit."""
    if not billing_enabled():
        return None
    plan = await active_plan(db, organization_id)
    if plan is None:
        return PAY_AS_YOU_GO_CONCURRENT_CALLS
    return plan.concurrent_calls or CONCURRENT_CALLS[plan.tier]


async def call_limit_reached(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    caller: str | None = None,
    lock: bool = True,
) -> CallLimit | None:
    """The limit a new call would pass, else None: the workspace's limit
    when it already has that many live phone calls, or CALLS_PER_CALLER when
    ``caller`` (a call in) already has that many. Each has its own
    ``end_reason``, so the owner reads which one refused the call. Takes ``org_lock`` and
    keeps it until the transaction ends: commit the new call row in the same
    transaction, so two calls at the same moment cannot both take the last
    place. ``lock=False``: a quick check before slower work, without the
    lock; the locked check must still run before the call row."""
    limit = await call_limit(db, organization_id)
    if limit is None:
        return None
    if lock:
        await org_lock(db, organization_id)
    if await live_phone_calls(db, organization_id) >= limit:
        return CallLimit(limit, CallEndReason.TOO_MANY_CALLS)
    if (
        caller is not None
        and await live_phone_calls(db, organization_id, caller=caller)
        >= CALLS_PER_CALLER
    ):
        return CallLimit(CALLS_PER_CALLER, CallEndReason.TOO_MANY_CALLS_FROM_CALLER)
    return None
