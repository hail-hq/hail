"""Routes for the number a workspace keeps in its cart: ``/numbers/hold``.
The rules are in :mod:`hailhq.core.number_holds`."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi import status as http_status
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES, enforce_route_limit
from hailhq.core.db import get_session
from hailhq.core.models import NumberHold, NumberOffer
from hailhq.core.number_holds import (
    NumberTaken,
    current_hold,
    end_hold,
    extend_hold,
    hold_number,
)
from hailhq.core.schemas import (
    NumberHoldExtend,
    NumberHoldRequest,
    NumberHoldResponse,
    NumberHoldState,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(
    prefix="/numbers/hold", tags=["numbers"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

# Each new hold can leave a reservation at the carrier that only ends with
# time. Picking through a list stays far below both. Extending has its own
# count, so picking never uses up what a checkout needs.
_PER_MINUTE = 12
_PER_HOUR = 40

TAKEN = "This number is not available any more. Request a new quote."
NOT_HELD = (
    "This number is not on hold for you now, or its hold cannot be made longer. "
    "Hold it again once its time is over."
)


def _limit(request: Request, org: UUID, name: str) -> None:
    enforce_route_limit(request, name, _PER_MINUTE, key=str(org))
    enforce_route_limit(request, f"{name}-hour", _PER_HOUR, key=str(org), per="hour")


def _out(hold: NumberHold) -> NumberHoldResponse:
    left = (hold.expires_at - datetime.now(timezone.utc)).total_seconds()
    return NumberHoldResponse(
        e164=hold.e164,
        country_code=hold.country_code,
        number_type=hold.number_type,
        expires_at=hold.expires_at,
        seconds_left=max(int(left), 0),
        active=left > 0,
        exclusive=left > 0
        and hold.reserved_until is not None
        and hold.reserved_until >= hold.expires_at,
    )


@router.get("", response_model=NumberHoldState)
async def get_number_hold(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> NumberHoldState:
    """The number your workspace has on hold, and how long it still has.

    A hold that ended stays here with `active: false` until you hold another
    number or buy this one: the number is back on sale."""
    hold = await current_hold(db, principal.organization_id)
    return NumberHoldState(hold=_out(hold) if hold else None)


@router.put(
    "",
    response_model=NumberHoldResponse,
    responses={
        404: {"description": "The quote does not exist for this organization."},
        409: {"description": "The quote expired, or the number is taken."},
        422: {
            "description": (
                "The number needs a verification first, or our team orders it."
            )
        },
    },
)
async def put_number_hold(
    body: NumberHoldRequest,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> NumberHoldResponse:
    """Keep a quoted number for your workspace for a few minutes before you buy.

    While it is on hold, no other workspace sees it in a search or can buy
    it. With `exclusive: true` the carrier keeps it too, so nobody anywhere
    can buy it. A workspace holds one number at a time: another one ends the
    hold before it. Asking again for a number still on hold changes nothing,
    so its time never starts over. Nothing is charged, and you can buy a
    number without a hold: POST /numbers, as usual.

    Only a number you can buy now can be held. One that needs a verification
    first waits with POST /numbers/pending-purchases.
    """
    org = principal.organization_id
    _limit(request, org, "number-hold")
    quote = await db.scalar(
        select(NumberOffer).where(
            NumberOffer.id == body.quote_id, NumberOffer.organization_id == org
        )
    )
    if quote is None:
        raise HTTPException(status_code=404, detail="Number quote not found")
    offer = quote.offer or {}
    if offer.get("by_request") or not offer.get("e164"):
        raise unprocessable(
            "This number is set up by our team. Ask support for it.",
            loc=["body", "quote_id"],
        )
    if offer.get("readiness") != "ready":
        raise unprocessable(
            "This number needs a verification first: use "
            "POST /numbers/pending-purchases.",
            loc=["body", "quote_id"],
        )
    if quote.expires_at <= datetime.now(timezone.utc):
        # The number may be gone since: only a fresh search knows.
        held = await current_hold(db, org)
        if held is None or held.e164 != offer["e164"] or not _out(held).active:
            raise HTTPException(
                status_code=409, detail="Quote expired; refresh number offers"
            )
    try:
        return _out(await hold_number(db, org, quote))
    except NumberTaken:
        raise HTTPException(status_code=409, detail=TAKEN) from None


@router.post(
    "/extend",
    response_model=NumberHoldResponse,
    responses={409: {"description": "You do not hold this number now."}},
)
async def extend_number_hold(
    body: NumberHoldExtend,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> NumberHoldResponse:
    """Keep the number on hold while a payment page is open.

    Call it right before you send the buyer to pay. It makes the hold last
    long enough for a checkout, and never shortens it."""
    _limit(request, principal.organization_id, "number-hold-extend")
    hold = await extend_hold(db, principal.organization_id, body.e164)
    if hold is None:
        raise HTTPException(status_code=409, detail=NOT_HELD)
    return _out(hold)


@router.delete("", status_code=http_status.HTTP_204_NO_CONTENT)
async def release_number_hold(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Give the number on hold back: it is on sale again at once.

    With nothing on hold, this does nothing."""
    await end_hold(db, principal.organization_id)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)
