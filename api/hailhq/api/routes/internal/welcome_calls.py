"""POST /internal/welcome-calls — hail-website → API.

hail-website calls this when a new user gives a phone number on the signup
contact card. Hail then calls that phone once, about 45 seconds later, with
its own AI voice agent, and pays for the call (``hailhq.api.welcome_calls``).

Idempotent per user: a second request for the same user returns the first
row (200) and never places a second call. The one change it makes: a call
that still waits for its first code (scheduled, never dialed, its phone not
proved) moves to the phone the request names, so a mistyped phone can be
corrected. A proved or placed call never moves. A phone another user's
welcome call holds is refused with 409; a phone a corrected call left
gets no fresh free codes (they count per phone too).

Hail's pool line rings only a phone the workspace proved with a code.
``phone_proved`` false: the website sends a phone check code (free for this
phone while the call waits); the call goes out once the code is typed back.

Shared-secret HMAC auth, same as the rest of ``routes/internal/`` — see
``routes/internal/auth.py``. Not in the public OpenAPI spec.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

import phonenumbers
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.errors import unprocessable
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.db import get_session
from hailhq.core.models import WelcomeCall
from hailhq.core.pool import phone_proved_by_code
from hailhq.core.welcome_calls import DIAL_DELAY, HOURLY_CAP
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)

_BAD_PHONE = "Enter the phone in E.164, for example +12025550123."
_PHONE_TAKEN = "This phone already had a welcome call."
_CAP_REACHED = "Too many welcome calls this hour."


def _one_line(value: str) -> str:
    """Spaces and line breaks folded to single spaces: the values go into an
    email subject and a model prompt."""
    return " ".join(value.split())


class WelcomeCallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    organization_id: UUID
    phone_e164: str = Field(max_length=32)
    first_name: str = Field(max_length=200)
    workspace_name: str = Field(max_length=200)
    email: str = Field(max_length=320)

    @field_validator("first_name", "workspace_name", "email")
    @classmethod
    def _single_line(cls, value: str) -> str:
        value = _one_line(value)
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("email")
    @classmethod
    def _has_at(cls, value: str) -> str:
        if "@" not in value or " " in value:
            raise ValueError("must be an email address")
        return value


class WelcomeCallOut(BaseModel):
    id: UUID
    user_id: UUID
    organization_id: UUID
    phone_e164: str
    # scheduled, calling, answered, unanswered or refused.
    status: str
    due_at: datetime
    attempts: int
    created_at: datetime
    # Whether the workspace proved the phone with a code. False: the call
    # waits, still scheduled, until a code sent to it is typed back.
    phone_proved: bool = False


async def _out(db: AsyncSession, row: WelcomeCall) -> WelcomeCallOut:
    out = WelcomeCallOut.model_validate(row, from_attributes=True)
    out.phone_proved = await phone_proved_by_code(
        db, row.organization_id, row.phone_e164
    )
    return out


async def _move_if_waiting(
    db: AsyncSession, row: WelcomeCall, organization_id: UUID, phone: str
) -> None:
    """Move the user's call to ``phone`` while it still waits for its first
    code: same workspace, scheduled, never dialed, its phone not proved.
    The request time stays, so the free codes (counted across the
    workspace's phones) and their window are not renewed by a move."""
    if (
        row.phone_e164 == phone
        or row.organization_id != organization_id
        or row.status != "scheduled"
        or row.attempts
        or row.opted_out_at is not None
        or await phone_proved_by_code(db, row.organization_id, row.phone_e164)
    ):
        return
    taken = await db.scalar(
        select(WelcomeCall.id).where(
            WelcomeCall.phone_e164 == phone, WelcomeCall.id != row.id
        )
    )
    if taken is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=_PHONE_TAKEN
        )
    # Only a row still waiting: a worker that picked it meanwhile wins. The
    # phone's unique key is not deferred, so a request that took the phone
    # since the check above fails the UPDATE itself, not the commit.
    try:
        moved = await db.scalar(
            update(WelcomeCall)
            .where(
                WelcomeCall.id == row.id,
                WelcomeCall.status == "scheduled",
                WelcomeCall.attempts == 0,
            )
            .values(phone_e164=phone)
            .returning(WelcomeCall.id)
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=_PHONE_TAKEN
        ) from None
    await db.refresh(row)
    if moved is not None:
        logger.info("welcome call %s moved to a corrected phone", row.id)


def _normalize(phone: str) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"]) from None
    # Valid, not only possible, and 7 to 15 digits like the table's E.164
    # CHECK: a short number (+431111) would fail the insert with a 500
    # instead of this 422.
    if not phonenumbers.is_valid_number(parsed):
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    if not 7 <= len(e164) - 1 <= 15:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    return e164


async def _by_user(db: AsyncSession, user_id: UUID) -> WelcomeCall | None:
    return (
        await db.execute(select(WelcomeCall).where(WelcomeCall.user_id == user_id))
    ).scalar_one_or_none()


@router.post(
    "/welcome-calls",
    response_model=WelcomeCallOut,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        200: {"description": "The user already has a welcome call: that row."},
        409: {"description": "This phone already had a welcome call."},
        422: {"description": "The phone is not a valid number, or a field is bad."},
        429: {"description": "The hourly cap on new welcome calls is reached."},
    },
)
async def create_welcome_call(
    body: WelcomeCallIn,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WelcomeCallOut:
    phone = _normalize(body.phone_e164)
    existing = await _by_user(db, body.user_id)
    if existing is not None:
        response.status_code = http_status.HTTP_200_OK
        await _move_if_waiting(db, existing, body.organization_id, phone)
        return await _out(db, existing)
    # One request at a time past this point, until the transaction ends, so
    # requests at the same moment cannot all pass the count below.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("welcome_calls"))))
    recent = await db.scalar(
        select(func.count())
        .select_from(WelcomeCall)
        .where(WelcomeCall.created_at > func.now() - timedelta(hours=1))
    )
    if (recent or 0) >= HOURLY_CAP:
        logger.warning("welcome call refused: hourly cap of %d reached", HOURLY_CAP)
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS, detail=_CAP_REACHED
        )
    # Both unique keys at once: two requests at the same moment, for one
    # user or one phone, insert one row.
    inserted = await db.scalar(
        pg_insert(WelcomeCall)
        .values(
            user_id=body.user_id,
            organization_id=body.organization_id,
            phone_e164=phone,
            first_name=body.first_name,
            workspace_name=body.workspace_name,
            email=body.email,
            due_at=func.now() + DIAL_DELAY,
        )
        .on_conflict_do_nothing()
        .returning(WelcomeCall.id)
    )
    await db.commit()
    if inserted is None:
        existing = await _by_user(db, body.user_id)
        if existing is not None:
            response.status_code = http_status.HTTP_200_OK
            return await _out(db, existing)
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=_PHONE_TAKEN
        )
    row = await db.get(WelcomeCall, inserted)
    assert row is not None
    logger.info("welcome call %s scheduled", row.id)
    return await _out(db, row)
