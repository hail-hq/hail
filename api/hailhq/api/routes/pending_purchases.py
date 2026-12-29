"""Routes for numbers Hail buys once their verification is approved:
``/numbers/pending-purchases``. How and when Hail buys is in
:mod:`hailhq.api.pending_purchases`."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.number_orders import TOP_UP_REMINDER_GAP, load_quote
from hailhq.api.number_setup import (
    claim_filings,
    name_answer,
    note_purchase_ended,
    parse_flow,
    picked_e164,
)
from hailhq.api.pending_purchases import (
    held_state,
    papers_by_purchase,
    picked_offer,
    waiting,
    waiting_clause,
)
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.call_flows import check_flow_before_number
from hailhq.core.call_flows import pending_flows
from hailhq.core.carrier_offer import CarrierOffer
from hailhq.core.db import get_session, org_lock
from hailhq.core.models import Agent, NumberOffer
from hailhq.core.schemas import (
    PendingPurchase,
    PendingPurchaseCreate,
    PendingPurchaseList,
    PendingPurchaseUpdate,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(
    prefix="/numbers/pending-purchases",
    tags=["numbers"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

# What names who answers the number.
Answer = PendingPurchaseCreate | PendingPurchaseUpdate

NOBODY = {"connect_agent_id": None, "call_flow": None}

NOT_FOUND = "Pending purchase not found"
ORDER_UNKNOWN = "The last order for this number may still complete; get a new quote"
BOUGHT = "This number is bought already."
OWNED = "You already have this number."
ORDERED = (
    "You already ordered this number and the order is still being completed. "
    "See when it is ready with GET /numbers."
)


def _check_price(
    expected_cents: int | None, agreed_cents: int, waiting_id: UUID | None = None
) -> None:
    """Refuse a purchase at a price the caller did not agree to.
    ``waiting_id``: the purchase of this number that waits already, and keeps
    waiting at its own price after the refusal."""
    if expected_cents is None or expected_cents == agreed_cents:
        return
    if waiting_id is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "price differs from your expected total: a purchase of this "
                f"number already waits at ${agreed_cents / 100:.2f} for setup and "
                f"the first month ({waiting_id}). Cancel it first to ask at "
                "the new price"
            ),
        )
    raise HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail=(
            "price differs from your expected total: setup and the first "
            f"month are ${agreed_cents / 100:.2f}"
        ),
    )


def _out(row: NumberOffer) -> PendingPurchase:
    # The number the workspace picked, also after a pass wrote a live offer.
    offer = CarrierOffer.model_validate(picked_offer(row))
    # A carrier order that failed stops the purchase, with its number id set.
    state = (
        "stopped"
        if row.buy_stopped_at is not None
        else "bought" if row.number_id is not None else "waiting"
    )
    return PendingPurchase(
        id=row.id,
        e164=offer.e164,
        country_code=offer.country_code,
        number_type=offer.number_type,
        capabilities=offer.capabilities,
        locality=offer.locality,
        region=offer.region,
        subject_type=row.buy_subject_type,
        agreed_cents=row.buy_agreed_cents,
        state=state,
        stopped_reason=row.buy_stopped_reason,
        number_id=row.number_id,
        connect_agent_id=row.buy_connect_agent_id,
        created_at=row.buy_when_approved_at,
    )


async def _with_papers(
    db: AsyncSession, org: UUID, items: list[PendingPurchase]
) -> list[PendingPurchase]:
    """Fill in, for those that wait, the verification that buys each and the
    credit it set aside. One read for all of them."""
    if any(item.state == "waiting" for item in items):
        papers = await papers_by_purchase(db, org)
        # One that ended since the rows were read is left out of this answer.
        items = [i for i in items if i.state != "waiting" or i.id in papers]
        for item in items:
            if found := papers.get(item.id):
                item.verification_id = found.id
                item.verification_state = found.state
                item.buys_after = found.buys_after
                item.set_aside_cents = found.set_aside_cents
    return items


async def _answers(
    db: AsyncSession, org: UUID, rows: Sequence[NumberOffer]
) -> list[PendingPurchase]:
    """The purchases as the workspace reads them. One read of each kind for
    all of them."""
    items = [_out(row) for row in rows]
    saved = [
        (item, flow)
        for item, row in zip(items, rows, strict=True)
        if row.buy_call_flow is not None
        and (flow := parse_flow(row.buy_call_flow)) is not None
    ]
    if saved:
        shown = await pending_flows(db, org, [flow for _, flow in saved])
        for (item, _), flow in zip(saved, shown, strict=True):
            item.call_flow = flow
    return await _with_papers(db, org, items)


async def _check_agent(db: AsyncSession, org: UUID, agent_id: UUID) -> None:
    """The agent is one of the workspace. One with calls or texts off, or a
    paused one, passes, as in PATCH /numbers/{id}."""
    agent = await db.get(Agent, agent_id)
    if agent is None or agent.organization_id != org:
        raise unprocessable("agent not found", loc=["body", "connect_agent_id"])


async def _check_answer(
    db: AsyncSession, org: UUID, row: NumberOffer, body: Answer
) -> None:
    """Refuse an agent or a call flow the number could not have."""
    if body.connect_agent_id is not None:
        await _check_agent(db, org, body.connect_agent_id)
    if body.call_flow is not None:
        if "voice" not in CarrierOffer.model_validate(picked_offer(row)).capabilities:
            raise unprocessable(
                "this number has no voice capability", loc=["body", "call_flow"]
            )
        await check_flow_before_number(db, org, body.call_flow, "call_flow")


def _name(row: NumberOffer, body: Answer) -> None:
    """Save who answers the number, as the request names them, or nobody for
    null. Left out: what is saved stays."""
    fields: dict = {}
    if "connect_agent_id" in body.model_fields_set:
        fields["connect_agent_id"] = body.connect_agent_id
    if "call_flow" in body.model_fields_set:
        fields["call_flow"] = body.call_flow and body.call_flow.model_dump(
            mode="json", exclude={"version"}
        )
    name_answer(row, fields)


async def _leave_setup(db: AsyncSession, row: NumberOffer, body: Answer) -> None:
    """Naming an agent or a call flow takes a purchase that waits already out
    of the onboarding setup: to a setup that waited for it, it ended."""
    if (
        (body.connect_agent_id is not None or body.call_flow is not None)
        and waiting(row)
        and row.buy_agent_owes is None
    ):
        await note_purchase_ended(db, row, datetime.now(timezone.utc))


@router.get("", response_model=PendingPurchaseList)
async def list_pending_purchases(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PendingPurchaseList:
    """Numbers Hail buys once their verification is approved: the waiting ones
    first, then the ones it bought or stopped on in the last days, each newest
    first."""
    rows = (
        (
            await db.execute(
                select(NumberOffer)
                .where(
                    NumberOffer.organization_id == principal.organization_id,
                    NumberOffer.buy_when_approved_at.is_not(None),
                )
                .order_by(
                    waiting_clause().desc(), NumberOffer.buy_when_approved_at.desc()
                )
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    items = await _answers(db, principal.organization_id, rows)
    return PendingPurchaseList(items=items)


@router.post(
    "",
    response_model=PendingPurchase,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        404: {"description": "The quote does not exist."},
        409: {
            "description": "The quoted number is bought already, the workspace has or ordered it, or expected_total_cents differs from the price."
        },
        422: {
            "description": "The number needs no documents, cannot be bought this way, or not for this subject, or the agent or the call flow is refused."
        },
    },
)
async def create_pending_purchase(
    body: PendingPurchaseCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PendingPurchase:
    """Buy a quoted number once a verification is approved.

    For a number that needs an ID or documents first. Hail buys the number
    once a verification of `subject_type` for its country and type is
    approved: the number itself while it is free, else the closest one of
    the same type (same place first) at no more than the quoted setup and
    first month. Your credits pay it as a purchase does. File the
    verification with POST /verifications: the newest one sent for this
    number names the person or company it is registered to, and only an
    approval of that same one buys it. With none sent for it, an approval
    you already have buys it after 24 hours. Asking again for the same number
    returns the same purchase.

    `connect_agent_id` names the agent that answers the number once it is
    bought. `call_flow` says what happens when someone calls it, such as
    ringing a phone first: the agent then answers its texts only. With
    either, the setup saved at signup never goes on that number: it waits
    for the next one. Change them with
    PATCH /numbers/pending-purchases/{purchase_id}.
    """
    org = principal.organization_id
    await org_lock(db, org)
    row = await load_quote(db, org, body.quote_id)
    await _check_answer(db, org, row, body)
    # The number the workspace picked, also after a buy pass wrote a live offer.
    offer = CarrierOffer.model_validate(picked_offer(row))
    if offer.by_request or not offer.e164:
        raise unprocessable(
            "This number is set up by our team, not bought through the API. Ask support for it.",
            loc=["body", "quote_id"],
        )
    if not offer.subject_types:
        raise unprocessable(
            "This number needs no documents: buy it with POST /numbers.",
            loc=["body", "quote_id"],
        )
    if body.subject_type not in offer.subject_types:
        raise unprocessable(
            "This number cannot be registered for this subject_type",
            loc=["body", "subject_type"],
        )
    if row.number_id is not None:
        # Bought, or an order whose result at the carrier is unknown (it may
        # still complete): never a second order on this quote.
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=BOUGHT if row.buy_stopped_at is None else ORDER_UNKNOWN,
        )
    held = await held_state(db, org, offer.e164)
    if held is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=OWNED if held == "active" else ORDERED,
        )
    # One waiting purchase per number: a second quote of it returns the
    # first, now for this subject.
    same = (
        (
            await db.execute(
                select(NumberOffer)
                .where(
                    NumberOffer.organization_id == org,
                    NumberOffer.id != row.id,
                    picked_e164() == offer.e164,
                    waiting_clause(),
                )
                .order_by(NumberOffer.buy_when_approved_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if same is not None:
        _check_price(body.expected_total_cents, same.buy_agreed_cents, same.id)
        if same.buy_subject_type == body.subject_type:
            await _leave_setup(db, same, body)
            _name(same, body)
            [out] = await _answers(db, org, [same])
            await db.commit()
            return out
        # For another subject: that purchase starts fresh, at its price.
        row = same
        offer = CarrierOffer.model_validate(picked_offer(row))
        agreed = same.buy_agreed_cents
    else:
        agreed = offer.setup_cents + offer.monthly_cents
        _check_price(body.expected_total_cents, agreed)
    await _leave_setup(db, row, body)
    if not waiting(row) or row.buy_subject_type != body.subject_type:
        # A fresh start: the picked number, searched for on the next pass.
        if not waiting(row):
            # A stopped one forgets who it named.
            name_answer(row, NOBODY)
        row.offer = picked_offer(row)
        row.expires_at = datetime.now(timezone.utc)
        row.buy_when_approved_at = datetime.now(timezone.utc)
        row.buy_subject_type = body.subject_type
        row.buy_agreed_cents = agreed
        row.buy_stopped_at = None
        row.buy_stopped_reason = None
        # It may ask for a top-up again. A recent reminder stays: it limits
        # the workspace to one per TOP_UP_REMINDER_GAP.
        row.short_of_funds_at = None
        if (
            row.reminded_at is not None
            and row.reminded_at <= datetime.now(timezone.utc) - TOP_UP_REMINDER_GAP
        ):
            row.reminded_at = None
        await claim_filings(db, row)
    _name(row, body)
    [out] = await _answers(db, org, [row])
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=org,
        api_key_id=principal.api_key_id,
        action="number.pending_purchase.create",
        resource_type="number_offer",
        resource_id=row.id,
        payload={"e164": offer.e164, "subject_type": body.subject_type},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return out


async def _load(db: AsyncSession, org: UUID, purchase_id: UUID) -> NumberOffer:
    try:
        row = await load_quote(db, org, purchase_id)
    except HTTPException:
        raise HTTPException(status_code=404, detail=NOT_FOUND) from None
    if row.buy_when_approved_at is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return row


@router.patch(
    "/{purchase_id}",
    response_model=PendingPurchase,
    responses={
        404: {"description": "The pending purchase does not exist, or it stopped."},
        409: {"description": "The number is bought already."},
        422: {"description": "The agent or the call flow is refused."},
    },
)
async def update_pending_purchase(
    purchase_id: UUID,
    body: PendingPurchaseUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PendingPurchase:
    """Change who answers a number while Hail waits to buy it.

    `connect_agent_id` and `call_flow` mean what they do in
    POST /numbers/pending-purchases. Only the ones you send change, and null
    removes one. This never starts a stopped purchase again. Once the number
    is bought, use PATCH /numbers/{number_id} and
    PUT /numbers/{number_id}/call-flow.
    """
    org = principal.organization_id
    await org_lock(db, org)
    row = await _load(db, org, purchase_id)
    # A failed order stops the purchase with its number id kept.
    if row.buy_stopped_at is not None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if row.number_id is not None:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=BOUGHT)
    await _check_answer(db, org, row, body)
    await _leave_setup(db, row, body)
    _name(row, body)
    [out] = await _answers(db, org, [row])
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=org,
        api_key_id=principal.api_key_id,
        action="number.pending_purchase.update",
        resource_type="number_offer",
        resource_id=purchase_id,
        payload={"e164": out.e164, "fields": sorted(body.model_fields_set)},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return out


@router.delete(
    "/{purchase_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={
        404: {"description": "The pending purchase does not exist."},
        409: {"description": "The number is bought already."},
    },
)
async def cancel_pending_purchase(
    purchase_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Stop a pending purchase: Hail will not buy the number.

    A verification you filed stays; its set-aside credit comes back when it
    is rejected, cancelled, or approved and left unused."""
    org = principal.organization_id
    await org_lock(db, org)
    row = await _load(db, org, purchase_id)
    # A failed order stops the purchase with its number id kept: stopped,
    # not bought.
    if row.number_id is not None and row.buy_stopped_at is None:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=BOUGHT)
    picked = picked_offer(row)
    e164 = picked.get("e164")
    if row.buy_stopped_at is None:
        # A setup that waited for it counts numbers from now on.
        await note_purchase_ended(db, row, datetime.now(timezone.utc))
    # Back to a plain quote of the number the workspace picked (no failed
    # order on it).
    row.offer = picked
    # An order whose result is unknown keeps its number id: the quote then
    # replays that order, never a second one.
    row.buy_when_approved_at = None
    row.buy_subject_type = None
    row.buy_agreed_cents = None
    row.buy_stopped_at = None
    row.buy_stopped_reason = None
    name_answer(row, NOBODY)
    # No top-up reminder for a number Hail no longer buys.
    row.short_of_funds_at = None
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=org,
        api_key_id=principal.api_key_id,
        action="number.pending_purchase.cancel",
        resource_type="number_offer",
        resource_id=purchase_id,
        payload={"e164": e164},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)
