"""Routes for phone checks: proof the workspace can answer a phone that Hail
forwards or hands calls to.

POST /phone-checks - send a 6-digit code by text or by a short call.
POST /phone-checks/{id}/confirm - check the code.
GET /phone-checks - the workspace's checks.
DELETE /phone-checks/{id} - stop a phone: it is never dialed until a new
code is confirmed.

The code reaches only the phone: no Sms row, no Call metadata, no event,
transcript or webhook holds it. The code text goes straight to the carrier;
the code call carries it only in the voicebot's dispatch.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

import phonenumbers
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.connected_numbers import finish_check_call
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.funds import FUNDS_RESPONSES, require_funds
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.api.usage import write_usage_event
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.carrier_routing import sms_route, voice_route
from hailhq.core.compliance_gate import (
    check_call_allowed,
    check_channel_suspended,
    check_sms_allowed,
)
from hailhq.core.config import settings
from hailhq.core.db import get_session, session_scope
from hailhq.core.handover import country_of
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Call, PhoneCheck, PhoneNumber
from hailhq.core.phone_checks import (
    PHONE_CHECK_CALL_META,
    PHONE_CHECK_LINE_SECONDS,
    PHONE_CHECK_MAX_DURATION_SECONDS,
    PHONE_CHECK_RING_SECONDS,
    CheckNotFound,
    CodeExpired,
    CodeWrong,
    PhoneIsHailNumber,
    TooManyCodes,
    confirm_code,
    issue_code,
    stop_check,
)
from hailhq.core.pool import CALL_META_FROM_POOL, claim_pool_number
from hailhq.core.pricing_tier import classify_pricing_tier
from hailhq.core.schemas import (
    PhoneCheckConfirm,
    PhoneCheckCreate,
    PhoneCheckListResponse,
    PhoneCheckResponse,
)
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.sender_id import resolve_sender
from hailhq.core.sms_setup import org_messaging_service_sid
from hailhq.core.sms_trial import trial_sender
from hailhq.core.telephony_catalog import sells_in
from livekit.api import SipCallError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/phone-checks",
    tags=["phone-checks"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

_BAD_PHONE = "Enter the phone in E.164, for example +12025550123."
_NOT_SOLD = "Hail cannot send a code to this country. Use a phone in another country."
_NO_TEXT_SENDER = "Texts to this country cannot carry a code. Use a call instead."
_TEXT_REFUSED = "Hail could not text this phone. Check the number, or use a call."
_SEND_FAILED = "Hail could not send the code. Try again."
_NO_CALL_LINE = (
    "Hail could not place the call right now. Try again in a few minutes, or "
    "use a text."
)
_VOICE_SUSPENDED = "Calls are suspended for this workspace. Contact support."
_NOT_SET_UP = "Phone checks are not set up on this server."
_US_CA = frozenset({"US", "CA"})

_NOT_FOUND_RESPONSE: dict = {404: {"description": "Phone check not found."}}


def _response(row: PhoneCheck) -> PhoneCheckResponse:
    if row.stopped_at is not None:
        status = "stopped"
    elif row.verified_at is not None:
        status = "verified"
    else:
        status = "pending"
    return PhoneCheckResponse(
        id=row.id,
        phone_e164=row.phone_e164,
        method=row.method,
        status=status,
        verified_at=row.verified_at,
        created_at=row.created_at,
    )


def _normalize(phone: str) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"]) from None
    if not phonenumbers.is_possible_number(parsed):
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _code_text(code: str, *, opt_out: bool) -> str:
    text = f"Your Hail code is {code}. It expires in 10 minutes."
    # A shared US number takes STOP and HELP; a sender name cannot.
    return f"{text} Reply STOP to opt out, HELP for help." if opt_out else text


def _usage_ref(check_id: UUID, phone: str, sends: int) -> str:
    """The rater reads the price tier from the third field, as for
    ``sms:{id}:{tier}``. The send number keeps each code text's ref unique."""
    return f"phone_check:{check_id}:{classify_pricing_tier(phone)}:{sends}"


@router.post(
    "",
    status_code=http_status.HTTP_201_CREATED,
    response_model=PhoneCheckResponse,
    responses={
        **FUNDS_RESPONSES,
        403: {
            "description": (
                "The phone is on a do-not-contact list, the destination is "
                "blocked, or the workspace cannot send texts or place calls now."
            )
        },
        422: {
            "description": (
                "The phone is not a valid number, is a Hail number, is in a "
                "country Hail does not serve, could not be texted, or a text "
                "cannot carry a code there (use a call)."
            )
        },
        **merge_rate_limited_responses(
            {
                429: {
                    "description": "Too many codes sent. Try again later.",
                    "headers": {
                        "Retry-After": {
                            "description": "Seconds until a new code can be sent.",
                            "schema": {"type": "integer"},
                        }
                    },
                }
            },
            GENERAL_RATE_LIMITED_RESPONSES,
        ),
        502: {
            "description": (
                "Hail could not send the code text. The code may still arrive."
            )
        },
        503: {
            "description": (
                "Hail could not place the code call now, or phone checks are "
                "not set up on this server."
            )
        },
    },
)
async def start_phone_check(
    body: PhoneCheckCreate,
    background: BackgroundTasks,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> PhoneCheckResponse:
    """Send a 6-digit code to a phone the workspace wants to forward or hand
    calls to.

    `sms` texts the code. `call` places a short call that reads the code
    twice, in `language`, for phones that cannot get texts; it returns as
    soon as the call starts ringing. The code expires in 10 minutes and a
    new code replaces the old one. Code texts and calls are billed like any
    other text and call. Confirm the code with
    `POST /v1/phone-checks/{id}/confirm`.
    """
    phone = _normalize(body.phone_e164)
    country = country_of(phone)
    try:
        sold = country is not None and sells_in(country)
    except Exception:  # e.g. a missing catalog file
        logger.warning("catalog unreadable for a phone check", exc_info=True)
        sold = False
    if not sold:
        raise unprocessable(_NOT_SOLD, loc=["body", "phone_e164"])

    if body.method == "sms":
        return await _send_code_text(db, principal, phone, country)
    return await _send_code_call(db, principal, lk, background, phone, body.language)


def _denied(reason: str | None) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=reason)


async def _issue(db: AsyncSession, org_id: UUID, phone: str, method: str):
    try:
        return await issue_code(db, org_id, phone, method)
    except PhoneIsHailNumber as exc:
        await db.rollback()
        raise unprocessable(str(exc), loc=["body", "phone_e164"]) from exc
    except TooManyCodes as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    except SecretKeyMissing as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP
        ) from exc


async def _send_code_text(
    db: AsyncSession, principal: Principal, phone: str, country: str | None
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    # The sender: the HAIL sender name where the carrier allows it, else
    # Hail's shared US number for US and Canada phones.
    carrier = settings.sender_id_sms_carrier
    resolution = resolve_sender(phone, None, carrier=carrier)
    if resolution.kind == "alphanumeric":
        from_e164, provider_name, opt_out = resolution.sender_id, carrier, False
    elif country in _US_CA and (shared := await trial_sender(db)) is not None:
        from_e164, provider_name, opt_out = shared.e164, shared.provider, True
    else:
        raise unprocessable(_NO_TEXT_SENDER, loc=["body", "method"])

    gate = await check_sms_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _denied(gate.reason)
    await require_funds(db, principal, None, "text", to=phone)

    row, code = await _issue(db, org_id, phone, "sms")
    check_id, sends = row.id, len(row.send_log)
    provider = sms_route(provider_name)
    try:
        messaging_service_sid = None
        if resolution.kind == "alphanumeric" and (
            provider.sender_id_needs_messaging_service
        ):
            # As deliver_sms: a sender-name send names the workspace's
            # messaging service. issue_code holds the workspace lock.
            messaging_service_sid = await provider.ensure_messaging_service(
                org_id, await org_messaging_service_sid(db, org_id, provider_name)
            )
    except Exception as exc:
        # Nothing sent yet: drop the code and its send.
        logger.warning(
            "phone check sender setup failed for organization_id=%s (%s)",
            org_id,
            type(exc).__name__,
        )
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=_SEND_FAILED
        ) from None

    send_error = False
    try:
        result = await provider.send_sms(
            from_e164=from_e164,
            to_e164=phone,
            body=_code_text(code, opt_out=opt_out),
            status_callback_url=None,
            **(
                {"messaging_service_sid": messaging_service_sid}
                if messaging_service_sid
                else {}
            ),
        )
    except Exception as exc:
        # A timeout may come after the carrier sent the code: keep the code
        # and its send, or a script gets unlimited code texts. The type
        # only: an error text may hold the message body.
        logger.warning(
            "phone check code send failed for organization_id=%s (%s)",
            org_id,
            type(exc).__name__,
        )
        send_error = True
    else:
        if result.error_code is not None or result.status.lower() in {
            "failed",
            "undelivered",
        }:
            # The carrier refused: the code never reached the phone.
            await db.rollback()
            raise unprocessable(_TEXT_REFUSED, loc=["body", "phone_e164"])

    await db.commit()
    if send_error:
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=_SEND_FAILED
        )
    await write_usage_event(
        organization_id=org_id,
        channel="sms",
        units=result.segment_count,
        ref=_usage_ref(check_id, phone, sends),
    )
    return _response(row)


async def _send_code_call(
    db: AsyncSession,
    principal: Principal,
    lk: LiveKitClient | None,
    background: BackgroundTasks,
    phone: str,
    language: str,
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    # The call gate has no suspension check: POST /calls blocks a suspended
    # workspace elsewhere.
    if await check_channel_suspended(db, org_id, "voice"):
        raise _denied(_VOICE_SUSPENDED)
    gate = await check_call_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _denied(gate.reason)
    await require_funds(db, principal, None, "call")
    if lk is None:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP
        )

    row, code = await _issue(db, org_id, phone, "call")
    pool = await claim_pool_number(db, capability="voice")
    if pool is None:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NO_CALL_LINE
        )
    # Set by Hail only: POST /calls refuses phone_check_ keys. The code is
    # not here; it travels only in the voicebot's dispatch.
    call = Call(
        organization_id=org_id,
        from_number_id=pool.id,
        from_e164=pool.e164,
        to_e164=phone,
        provider=pool.provider,
        direction="outbound",
        status="ringing",
        voice_config={},
        max_duration_seconds=PHONE_CHECK_MAX_DURATION_SECONDS,
        metadata_={
            CALL_META_BILLED: True,
            CALL_META_FROM_POOL: True,
            PHONE_CHECK_CALL_META: str(row.id),
        },
    )
    db.add(call)
    await db.flush()
    pool.reserved_call_id = call.id
    response = _response(row)
    # Ends the workspace and phone locks before the dial.
    await db.commit()
    background.add_task(
        place_code_call, lk, call.id, org_id, pool.id, phone, code, language
    )
    return response


async def place_code_call(
    lk: LiveKitClient,
    call_id: UUID,
    organization_id: UUID,
    pool_id: UUID,
    phone: str,
    code: str,
    language: str,
) -> None:
    """Dial the phone from the pool line; the voicebot says the code once
    the phone answers, then hangs up. Waits ``PHONE_CHECK_LINE_SECONDS``
    after the answer, then closes the call, bills the answered time and
    frees the line. Runs after the response, in its own session. Never logs
    the code: errors by type only, since the dispatch request holds it.

    A restart in the middle leaves the call open: the stale call sweeper
    closes it (no customer webhook) and the pool sweeper frees the line."""
    async with session_scope() as db:
        room_name: str | None = None
        started_at: datetime | None = None
        answered_at: datetime | None = None
        failure: str | None = None
        stage = "carrier_route"
        try:
            pool = await db.get(PhoneNumber, pool_id)
            trunk_id, headers = await voice_route(db, pool)
            from_e164 = pool.e164
            await db.commit()  # no transaction open while it rings
            stage = "room_create"
            room_name = await lk.create_room(call_id)
            stage = "agent_dispatch"
            await lk.dispatch_agent(
                room_name=room_name,
                agent_name="hail-voicebot",
                metadata={
                    "call_id": str(call_id),
                    "phone_check_code": code,
                    "phone_check_language": language,
                },
            )
            stage = "sip_participant"
            started_at = datetime.now(timezone.utc)
            try:
                await lk.create_sip_participant(
                    room_name=room_name,
                    to_e164=phone,
                    from_e164=from_e164,
                    sip_trunk_id=trunk_id,
                    participant_identity=f"phone-check-{call_id}",
                    wait_until_answered=True,
                    ringing_timeout_seconds=PHONE_CHECK_RING_SECONDS,
                    # One attempt: a replay to another region could ring twice.
                    failover=False,
                    **({"headers": headers} if headers else {}),
                )
            except SipCallError as exc:
                logger.info(
                    "phone check call %s not answered (sip %s)",
                    call_id,
                    exc.sip_status_code,
                )
            else:
                answered_at = datetime.now(timezone.utc)
                await asyncio.sleep(PHONE_CHECK_LINE_SECONDS)
        except Exception as exc:
            logger.warning(
                "phone check call %s failed at %s (%s)",
                call_id,
                stage,
                type(exc).__name__,
            )
            if answered_at is None:
                failure = CallEndReason(f"{stage}_failed").value
        finally:
            try:
                # A failed statement leaves the transaction broken; the
                # finalize needs a clean one. Only reads are open here.
                await db.rollback()
            except Exception:
                logger.warning("rollback failed for phone check call %s", call_id)
            if room_name is not None:
                try:
                    await lk.delete_room(room_name)
                except Exception as exc:
                    logger.warning(
                        "could not delete phone check room %s (%s)",
                        room_name,
                        type(exc).__name__,
                    )
            await finish_check_call(
                db,
                call_id,
                organization_id,
                room_name,
                started_at,
                answered_at,
                failure,
            )


@router.post(
    "/{check_id}/confirm",
    response_model=PhoneCheckResponse,
    responses={
        **_NOT_FOUND_RESPONSE,
        422: {
            "description": (
                "The code is wrong (the message says how many tries are "
                "left), or it expired. After 5 wrong tries, ask for a new code."
            )
        },
    },
)
async def confirm_phone_check(
    check_id: UUID,
    body: PhoneCheckConfirm,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PhoneCheckResponse:
    """Confirm a phone with the code it received. The phone is then
    verified: Hail may forward or hand calls to it."""
    try:
        row = await confirm_code(db, principal.organization_id, check_id, body.code)
    except CodeWrong as exc:
        # The try count must outlive this request, or a retry loop gets
        # unlimited tries.
        await db.commit()
        if exc.tries_left == 0:
            msg = "That code is wrong. Ask for a new code."
        else:
            tries = "try" if exc.tries_left == 1 else "tries"
            msg = f"That code is wrong. {exc.tries_left} {tries} left."
        raise unprocessable(msg, loc=["body", "code"]) from exc
    except CodeExpired as exc:
        await db.rollback()
        raise unprocessable(str(exc), loc=["body", "code"]) from exc
    except CheckNotFound as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except SecretKeyMissing as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP
        ) from exc
    response = _response(row)
    await db.commit()
    await _audit(principal, "phone_check.verify", response)
    return response


@router.get("", response_model=PhoneCheckListResponse)
async def list_phone_checks(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PhoneCheckListResponse:
    """List the workspace's phone checks, newest first."""
    rows = (
        await db.execute(
            select(PhoneCheck)
            .where(PhoneCheck.organization_id == principal.organization_id)
            .order_by(PhoneCheck.created_at.desc(), PhoneCheck.id.desc())
        )
    ).scalars()
    return PhoneCheckListResponse(items=[_response(r) for r in rows])


@router.delete(
    "/{check_id}",
    response_model=PhoneCheckResponse,
    responses=_NOT_FOUND_RESPONSE,
)
async def stop_phone_check(
    check_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PhoneCheckResponse:
    """Stop a phone: Hail never forwards or hands calls to it until a new
    code is confirmed. Any open code ends."""
    try:
        row = await stop_check(db, principal.organization_id, check_id)
    except CheckNotFound as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    response = _response(row)
    await db.commit()
    await _audit(principal, "phone_check.stop", response)
    return response


async def _audit(principal: Principal, action: str, check: PhoneCheckResponse) -> None:
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action=action,
        resource_type="phone_check",
        resource_id=check.id,
        payload={"phone": check.phone_e164},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
