"""Balance read primitives for the POST /v1/calls gate.

After the usage_events / rater split, hail/api no longer writes ledger rows
for usage — the website's private rater prices usage. Number acquisition
writes the first monthly debit immediately at the public catalog price.
This module exists only to read the balance for the gate.

Self-host behavior: the seeded "Self-hosted" organization carries a large
initial credit from migration 0001. Master-key (HAIL_API_KEY) auth scopes to
that org, so ``has_funds`` always returns True for it without any rater
running.

A workspace's plan also counts (hailhq.core.plans): with ``use`` given,
``has_funds`` passes while the plan month still includes that use, even
when the balance is empty.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal

from hailhq.core.models import AccountCredit, OrganizationPlan
from hailhq.core.plans import PlanUse, plan_covers
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Key stamped into calls.metadata at create time: True when the call was
# created by a billed principal (org API key), False for the self-host
# shared-key path. The internal agent-send routes read it to decide
# whether to run the funds gate mid-call — same posture as
# require_funds' api_key_id check. Same visible-metadata precedent as
# pool.CALL_META_FROM_POOL.
CALL_META_BILLED = "billed"

# Key stamped into an inbound call's metadata at call start when only the
# plan pays for it (the balance is 0 or below): its time limit is the one its
# plan hold was sized for, and a later agent step keeps it
# (hailhq.core.inbound_calls). A hold row alone does not say this: forward
# and handover dials write the same row.
CALL_META_PLAN_ONLY = "plan_only"

# Key stamped into a call's metadata (True, never False) when an agent on the
# call answers from the workspace's documents (hailhq.core.knowledge.access
# .agent_uses_knowledge). Set when the call starts with that agent, when a
# call flow's agent step takes the call over, or when the voicebot loads the
# documents for a call that was not marked yet (the knowledge base was turned
# on mid-call: the agent uses them, and the call is priced
# for them). Never cleared. Read from the agent's settings, not from whether
# the call searched, so the price is known before the call whenever it can be. hail-website's rater prices such a call's caller
# line at the Premium rate; the call price quote carries the same flag
# (hailhq.core.internal_webhook.quote_call_price). Hail sets it: a caller's
# own metadata key of that name is replaced.
CALL_META_DOCUMENTS = "answers_from_documents"

# Reason stamped when a forward is skipped because the org has no credit. The
# ingest check and the forward worker's send-time check both write it.
INSUFFICIENT_FUNDS = "insufficient_funds"

# Signature of ``has_funds``, for code that takes the funds check as a callback.
FundsCheck = Callable[[AsyncSession, uuid.UUID], Awaitable[bool]]

__all__ = [
    "CALL_META_BILLED",
    "CALL_META_DOCUMENTS",
    "CALL_META_PLAN_ONLY",
    "INSUFFICIENT_FUNDS",
    "FundsCheck",
    "answers_from_documents",
    "get_balance_cents",
    "has_email_funds",
    "has_funds",
    "has_paid",
    "monthly_fee_ref",
]


def answers_from_documents(metadata: dict | None) -> bool:
    """True when a call's metadata carries ``CALL_META_DOCUMENTS``."""
    return (metadata or {}).get(CALL_META_DOCUMENTS) is True


def monthly_fee_ref(
    organization_id: uuid.UUID, number_id: uuid.UUID, at: datetime
) -> str:
    """Ledger ref of a dedicated number's monthly fee for the month of ``at`` (UTC).

    The website's renewal rater builds the same string and skips a month whose
    ref already exists, so acquisition and renewal never charge one month twice.
    Change this format only together with the rater.
    """
    return f"monthly_fee:{organization_id}:{number_id}:dedicated_number:{at:%Y-%m}"


async def get_ledger_cents(db: AsyncSession, organization_id: uuid.UUID) -> Decimal:
    """The org's ledger SUM in cents, unrounded (0.1-cent precision)."""
    stmt = select(func.coalesce(func.sum(AccountCredit.amount_cents), 0)).where(
        AccountCredit.organization_id == organization_id
    )
    result = await db.execute(stmt)
    return Decimal(result.scalar_one() or 0)


async def get_balance_cents(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """Current balance for an org, in cents. SUM over the ledger.

    The ledger stores NUMERIC(14,1) (0.1-cent precision); this truncates
    toward zero, so 499.8 reads as 499 — sub-cent remainders never count
    in the caller's favor, which keeps the has_funds gate conservative.
    """
    return int(await get_ledger_cents(db, organization_id))


async def has_paid(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """True when the workspace ever bought credits or had a plan. What it can
    try for free (``hailhq.core.free_tests``) ends then."""
    if await db.scalar(
        select(OrganizationPlan.id)
        .where(
            OrganizationPlan.organization_id == organization_id,
            # A plan whose first payment never went through.
            OrganizationPlan.status.not_in(("incomplete", "incomplete_expired")),
        )
        .limit(1)
    ):
        return True
    return (
        await db.scalar(
            select(AccountCredit.id)
            .where(
                AccountCredit.organization_id == organization_id,
                AccountCredit.channel == "credit",
                AccountCredit.kind == "credit",
            )
            .limit(1)
        )
    ) is not None


async def has_funds(
    db: AsyncSession,
    organization_id: uuid.UUID,
    use: PlanUse | None = None,
    *,
    country: str | None = None,
) -> bool:
    """True when the org has a positive balance, or when ``use`` is given and
    its plan month still includes it (call minutes; texts to ``country``,
    the destination's ISO code; emails). ``use=None`` reads the balance
    only. Single source of truth for the gate."""
    if await get_balance_cents(db, organization_id) > 0:
        return True
    return use is not None and await plan_covers(
        db, organization_id, use, country=country
    )


async def has_email_funds(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """``has_funds`` for an email, as a ``FundsCheck``."""
    return await has_funds(db, organization_id, "email")
