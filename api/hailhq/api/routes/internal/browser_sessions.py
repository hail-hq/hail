"""Start and stop a conversation with an agent from the browser.

Website-only: a raw-body HMAC authenticates every request, and the website
checks who may talk to the agent. The rest is a phone call: the voicebot runs
it, and ``hailhq.core.browser_calls`` opens and prices it. The website reads
the status, transcript and charge from the ``calls`` row.
"""

import logging
from datetime import timedelta
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from hailhq.api.routes.calls import get_livekit
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.api.welcome_calls import passed_call_would_ring
from hailhq.core.browser_calls import (
    SETUP_SECONDS,
    Refusal,
    answered_talks,
    browser_identity,
    close_unanswered,
    open_browser_call,
)
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.directory import member_name
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Call, OrganizationMember, User
from hailhq.core.pool import phone_proved_by_code
from hailhq.core.schemas import (
    BROWSER,
    BROWSER_TRIAL_META,
    PASS_TO_PHONE_META,
    TERMINAL_CALL_STATUSES,
)
from livekit import api
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/browser-sessions",
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)

_REFUSAL_STATUS = {
    Refusal.AGENT_MISSING: 404,
    Refusal.SUSPENDED: 403,
    Refusal.ALREADY_STARTED: 409,
    Refusal.ALREADY_RUNNING: 409,
    Refusal.NO_CREDITS: 402,
    Refusal.FREE_USED: 402,
    Refusal.BUSY: 429,
    Refusal.PRICE_UNKNOWN: 503,
}


class Start(BaseModel):
    organization_id: UUID
    agent_id: UUID
    # Becomes the call id: a start sent twice opens one conversation.
    request_id: UUID
    # The signed-in person's own address and phone. Each is kept only when
    # the workspace confirmed it. The address also tells the agent the
    # person's name.
    email_recipient: str | None = Field(default=None, max_length=254)
    sms_recipient: str | None = Field(default=None, max_length=20)
    # The signup test run: the user whose phone can ring after this
    # conversation. A free one then leaves a minute for that call. Asked for a
    # person, the agent passes the caller on and the conversation ends, when
    # that call would ring (``Started.pass_to_phone``). The website then
    # starts the test run with ``after_talk`` (/internal/welcome-calls).
    ring_user_id: UUID | None = None


class Started(BaseModel):
    id: UUID
    url: str
    token: str
    seconds: int
    free: bool
    # Asked for a person, the agent passes the caller to their own phone.
    pass_to_phone: bool = False


class Stop(BaseModel):
    organization_id: UUID
    id: UUID


class Stopped(BaseModel):
    id: UUID
    status: str


async def _verified_email(
    db: AsyncSession, org: UUID, address: str | None
) -> str | None:
    """``address`` when a member of the workspace confirmed it."""
    if not address:
        return None
    return await db.scalar(
        select(User.email)
        .join(OrganizationMember, OrganizationMember.user_id == User.id)
        .where(
            OrganizationMember.organization_id == org,
            User.email_verified.is_(True),
            func.lower(User.email) == address.lower(),
        )
        .limit(1)
    )


async def _delete_room(lk: LiveKitClient, room: str) -> None:
    try:
        await lk.delete_room(room)
    except api.TwirpError as exc:
        if exc.code != "not_found":
            raise


async def _room_open(lk: LiveKitClient, call_id: UUID) -> bool:
    """Whether LiveKit still has the room. Unknown counts as open."""
    try:
        return await lk.room_exists(f"hail-{call_id}")
    except Exception:
        logger.warning("room of call_id=%s not checked", call_id, exc_info=True)
        return True


async def _end_unanswered_room(lk: LiveKitClient, call_id: UUID) -> None:
    """End the agent's job, then the room. The row is closed already."""
    room = f"hail-{call_id}"
    try:
        await lk.cancel_dispatches(room)
    except Exception:
        logger.warning("agent of call_id=%s not cancelled", call_id, exc_info=True)
    await _delete_room(lk, room)


async def _hang_up(lk: LiveKitClient, call_id: UUID) -> None:
    """End an answered conversation. The person leaves first, so the voicebot
    sees a hang-up like a caller's and not only a room that closed."""
    room = f"hail-{call_id}"
    try:
        await lk.remove_participant(room, browser_identity(call_id))
    except api.TwirpError as exc:
        if exc.code != "not_found":
            logger.warning("person of call_id=%s not removed", call_id, exc_info=True)
    except Exception:
        logger.warning("person of call_id=%s not removed", call_id, exc_info=True)
    await _delete_room(lk, room)


def _token(call: Call) -> str:
    """Lets one person into this one room, to talk and listen."""
    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(browser_identity(call.id))
        .with_ttl(timedelta(seconds=SETUP_SECONDS))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=call.livekit_room,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=False,
                can_publish_sources=["microphone"],
                can_update_own_metadata=False,
            )
        )
        .to_jwt()
    )


@router.post("", response_model=Started)
async def start(
    body: Start,
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient, Depends(get_livekit)],
):
    org = body.organization_id
    phone = body.sms_recipient
    if phone and not await phone_proved_by_code(db, org, phone):
        phone = None
    ring_user = body.ring_user_id
    passes = bool(
        ring_user and phone and await passed_call_would_ring(db, org, ring_user, phone)
    )
    ask = partial(
        open_browser_call,
        db,
        organization_id=org,
        agent_id=body.agent_id,
        request_id=body.request_id,
        contacts={
            "email": await _verified_email(db, org, body.email_recipient),
            "sms": phone,
        },
        keep_call=ring_user is not None,
        pass_to_phone=passes,
        name=(
            await member_name(db, org, body.email_recipient)
            if body.email_recipient
            else None
        ),
    )
    opened = await ask()
    if opened is Refusal.ALREADY_RUNNING:
        # One whose room is gone has ended: only its close is still to come.
        # Commit first: the workspace's lock must not wait for LiveKit.
        talks = await answered_talks(db, org)
        await db.commit()
        roomless = [talk for talk in talks if not await _room_open(lk, talk)]
        if roomless:
            opened = await ask(roomless=roomless)
    if isinstance(opened, Refusal):
        return JSONResponse({"refused": opened.value}, _REFUSAL_STATUS[opened])
    call = opened.call
    stage = CallEndReason.ROOM_CREATE_FAILED
    try:
        room = await lk.create_room(call.id)
        stage = CallEndReason.AGENT_DISPATCH_FAILED
        await lk.dispatch_agent(
            room_name=room, agent_name="hail-voicebot", metadata=opened.metadata
        )
        # Stopped while it started: hand out no way in.
        await db.refresh(call)
        if call.status in TERMINAL_CALL_STATUSES:
            await _end_unanswered_room(lk, call.id)
            return JSONResponse({"refused": "not_started"}, 503)
        return Started(
            id=call.id,
            url=settings.livekit_url,
            token=_token(call),
            seconds=call.max_duration_seconds or 0,
            free=bool(call.metadata_.get(BROWSER_TRIAL_META)),
            pass_to_phone=opened.metadata.get(PASS_TO_PHONE_META) is True,
        )
    except Exception:
        logger.warning("browser call_id=%s did not start", call.id, exc_info=True)
        try:
            await _delete_room(lk, f"hail-{call.id}")
        except Exception:
            logger.warning("room of call_id=%s not deleted", call.id, exc_info=True)
        await close_unanswered(db, call, failure=stage.value)
        await db.commit()
        return JSONResponse({"refused": "not_started"}, 503)


@router.post("/stop", response_model=Stopped)
async def stop(
    body: Stop,
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient, Depends(get_livekit)],
):
    """End the conversation, also from a page that lost its connection.
    Deleting the room ends the voicebot's job, which closes and bills an
    answered call like any other."""
    call = await db.get(Call, body.id)
    if (
        call is None
        or call.transport != BROWSER
        or call.organization_id != body.organization_id
    ):
        raise HTTPException(404, "Conversation not found.")
    if call.status not in TERMINAL_CALL_STATUSES:
        # The row first: the voicebot answers only an open one.
        closed = await close_unanswered(db, call, failure=None)
        await db.commit()
        if closed:
            await _end_unanswered_room(lk, call.id)
        else:
            await _hang_up(lk, call.id)
        await db.refresh(call)
    elif call.answered_at is None:
        # Asked again: the room may still be there from a delete that failed.
        await _delete_room(lk, f"hail-{call.id}")
    return Stopped(id=call.id, status=call.status)
