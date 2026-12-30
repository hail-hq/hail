"""``POST /internal/agent/extend-call``: the extend_call tool adds minutes.

The added minutes are billed like the rest of the call, so they follow the
balance cap of a call's start (``hailhq.core.call_allowance``): they are
added only when the workspace's plan minutes and balance pay for them, and
the call's hold grows by their price before the voicebot moves its
deadline. A call gets at most ``EXTEND_MAX_TOTAL_SECONDS`` extra in total.

``calls.max_duration_seconds`` grows in the same transaction: the
sweepers (``hailhq.core.reconcile``, ``hailhq.core.pool``) and the calls
at once count (``hailhq.core.plans``) read it, and must not close a call
that still runs.

The request names the new limit (``limit_seconds``), not the minutes to
add: a resent request (the voicebot client retries a timeout) asks for a
limit the call already has and adds nothing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.billing import CALL_META_BILLED, answers_from_documents
from hailhq.core.call_allowance import (
    available_cents,
    cap_seconds,
    fees_from_plan,
    hold,
    hold_parts,
    hold_until,
    paid_minutes,
    plan_minutes_left,
    plan_split,
    round_up_tenth,
)
from hailhq.core.call_limits import EXTEND_MAX_TOTAL_SECONDS
from hailhq.core.db import get_session, org_lock
from hailhq.core.handover import has_answered_handover
from hailhq.core.internal_webhook import quote_call_price, quotes_enabled
from hailhq.core.models import Call, CallBalanceHold, CallEvent
from hailhq.core.schemas import CALL_TRIAL_META, is_free_talk
from hailhq.core.welcome_calls import SAMPLE_STEP_META
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/agent",
    tags=["internal"],
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)

# The call's limit before its first extension, kept so the total stays
# within EXTEND_MAX_TOTAL_SECONDS.
EXTEND_BASE_META = "extend_base_seconds"
EXTENDED_EVENT_KIND = "time_extended"

Refusal = Literal["unavailable", "handover", "max_total", "balance", "price_unknown"]


class ExtendCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_id: UUID
    # The limit asked for, in seconds from the call's start: the current
    # limit plus the minutes to add.
    limit_seconds: int = Field(gt=0, le=24 * 60 * 60)


class ExtendCallResponse(BaseModel):
    ok: bool
    reason: Refusal | None = None
    # The call's limit now, extended or not. None when the call has none.
    max_duration_seconds: int | None = None
    # How much more a later request may still add.
    extend_left_seconds: int = 0


def _refuse(reason: Refusal, call: Call | None = None) -> ExtendCallResponse:
    limit = call.max_duration_seconds if call is not None else None
    return ExtendCallResponse(
        ok=False,
        reason=reason,
        max_duration_seconds=limit,
        extend_left_seconds=_left(call) if call is not None else 0,
    )


def _base(call: Call) -> int:
    return int(call.metadata_.get(EXTEND_BASE_META) or call.max_duration_seconds or 0)


def _left(call: Call) -> int:
    """Seconds an extension can still add: 0 under a minute, which the
    route refuses."""
    if not call.max_duration_seconds:
        return 0
    left = _base(call) + EXTEND_MAX_TOTAL_SECONDS - call.max_duration_seconds
    return left if left >= 60 else 0


async def _live(db: AsyncSession, call: Call | None) -> Refusal | None:
    if (
        call is None
        or call.status != "in_progress"
        or not call.max_duration_seconds
        # A free trial call, test run call or talk from the browser keeps its
        # length.
        or call.metadata_.get(CALL_TRIAL_META)
        or call.metadata_.get(SAMPLE_STEP_META)
        or is_free_talk(call.transport, call.metadata_)
    ):
        return "unavailable"
    if await has_answered_handover(db, call.id):
        # The handover limit applies from the answer; this one no longer does.
        return "handover"
    return None


@router.post("/extend-call", response_model=ExtendCallResponse)
async def extend_call(
    body: ExtendCallRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ExtendCallResponse:
    call = await db.get(Call, body.call_id)
    if (refused := await _live(db, call)) is not None:
        return _refuse(refused, call)
    assert call is not None
    billed = bool(call.metadata_.get(CALL_META_BILLED)) and quotes_enabled()
    quote = None
    if billed:
        # Before the lock: the quote is an HTTP call to the rater. End the
        # read first so a slow rater does not hold a pooled connection; the
        # call is read again under the lock below.
        await db.commit()
        quote = await quote_call_price(
            str(call.organization_id),
            [
                {
                    "direction": call.direction,
                    "carrier": call.provider,
                    "number_e164": call.to_e164 or "",
                    # The other phone inbound, the Hail number outbound.
                    "caller_e164": call.from_e164 or "",
                }
            ],
            documents=answers_from_documents(call.metadata_),
        )
        if quote is None:
            # Nothing is added at a price Hail does not know: unlike the
            # start of a call, there is no default limit to fall back on.
            logger.warning("extension price unknown for call %s", call.id)
            return _refuse("price_unknown", call)
    await org_lock(db, call.organization_id)
    call = (
        await db.execute(
            select(Call)
            .where(Call.id == body.call_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if (refused := await _live(db, call)) is not None:
        return _refuse(refused, call)
    assert call is not None
    held = (
        await db.execute(
            select(CallBalanceHold)
            .where(CallBalanceHold.call_id == call.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if held is not None and held.dials > 0:
        # Once a handover dial was approved, the hold also pays for the
        # contact's line, its ringing and its fee. Repricing that is the
        # handover route's job, so the call keeps the limit it has.
        return _refuse("handover", call)
    current = int(call.max_duration_seconds or 0)
    base = _base(call)
    target = min(body.limit_seconds, base + EXTEND_MAX_TOTAL_SECONDS)
    if body.limit_seconds <= current:
        # A resent request: the limit it asked for is already set.
        return ExtendCallResponse(
            ok=True, max_duration_seconds=current, extend_left_seconds=_left(call)
        )
    # Less than a minute more is no extension worth a turn.
    if target - current < 60:
        return _refuse("max_total", call)
    new_limit = target
    if quote is not None:
        now = datetime.now(timezone.utc)
        org = call.organization_id
        # Priced as if the call started now with the new limit, the way the
        # call start does (routes/calls.py _cap_to_balance), against the
        # money and plan minutes no other call holds. What this call holds
        # now (its start hold, or nothing) pays only for its own line, so
        # it is left out and replaced: the new hold pays for the whole call,
        # and no minute before the old limit goes unheld.
        plan_left = (
            await plan_minutes_left(db, org, exclude=call.id, now=now)
            if quote.plan_minutes_per_minute > 0 or quote.plan_minutes_per_call > 0
            else Decimal(0)
        )
        # The per-call fee first: from the plan when its minutes cover it.
        fee_paid, plan_left, fee_plan = fees_from_plan(
            plan_left, [(quote.cents_per_call, quote.plan_minutes_per_call)]
        )
        fee = quote.cents_per_call - fee_paid
        affordable, on_plan = plan_split(
            await available_cents(db, org, exclude=call.id, now=now),
            plan_left,
            quote,
            fee,
        )
        new_limit = min(target, cap_seconds(affordable))
        if new_limit - current < 60:
            return _refuse("balance", call)
        cents, plan = hold_parts(quote, fee, paid_minutes(new_limit), on_plan)
        since = call.started_at or call.requested_at
        elapsed = max(0, int((now - since).total_seconds()))
        until = hold_until(now, max(0, new_limit - elapsed))
        if held is None:
            await hold(
                db,
                call.id,
                cents,
                until,
                cents_per_minute=quote.cents_per_minute,
                cents_per_call=quote.cents_per_call,
                plan_minutes=plan + fee_plan,
            )
        else:
            # Replaced, not grown column by column (hold() keeps the larger
            # of each): the cents and plan minutes stay one priced pair, so
            # a call that moves from the balance to the plan does not keep
            # both.
            held.cents = round_up_tenth(cents)
            held.plan_minutes = plan + fee_plan
            held.hold_until = max(held.hold_until, until)
            held.cents_per_minute = quote.cents_per_minute
            held.cents_per_call = quote.cents_per_call
    call.max_duration_seconds = new_limit
    call.metadata_ = {**call.metadata_, EXTEND_BASE_META: base}
    call_id = call.id
    db.add(
        CallEvent(
            call_id=call_id,
            kind=EXTENDED_EVENT_KIND,
            payload={"from_seconds": current, "to_seconds": new_limit},
        )
    )
    # Read before the commit expires the row.
    left = _left(call)
    await db.commit()
    logger.info("call %s limit extended %ds -> %ds", call_id, current, new_limit)
    return ExtendCallResponse(
        ok=True, max_duration_seconds=new_limit, extend_left_seconds=left
    )


__all__ = ["EXTENDED_EVENT_KIND", "EXTEND_BASE_META", "router"]
