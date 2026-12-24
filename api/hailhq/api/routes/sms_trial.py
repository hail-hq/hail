"""Routes for trial texting.

GET /sms/trial - the workspace's trial status and texts left.
POST /sms/trial/phone - text a code to the workspace's own phone.
POST /sms/trial/phone/confirm - check the code; the phone then receives
trial texts.

The phone routes are for console sessions only: the consent tick and its
wording live in the console.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.numbers import own_texting_number
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.routes.phone_checks import (
    CODE_TEXT_SEND_SECONDS,
    code_kind,
    code_limited,
    codes_busy,
    gate_words,
)
from hailhq.api.routes.sms import _custom_sender_id
from hailhq.core.carrier_routing import sms_route
from hailhq.core.compliance_gate import check_sms_allowed
from hailhq.core.config import settings
from hailhq.core.db import get_session, independent_session_scope
from hailhq.core.free_codes import FreeCodesBusy, reserve_code
from hailhq.core.schemas import (
    SmsTrialPhoneConfirm,
    SmsTrialPhoneStart,
    SmsTrialResponse,
)
from hailhq.core.sender_id import customer_sender_id, shows_sender_id
from hailhq.core.sms_setup import org_messaging_service_sid
from hailhq.core.sms_trial import (
    SMS_TRIAL_LIMIT,
    TRIAL_PAUSED,
    CodeBudgetExceeded,
    CodeExpired,
    NoPendingCode,
    PhoneIsHailNumber,
    PhoneNotReachable,
    PhoneNotValid,
    PhoneStopped,
    PhoneTaken,
    TrialSender,
    WrongCode,
    code_text,
    confirm_phone,
    get_trial_phone,
    in_us_or_canada,
    start_phone_proof,
    takes_replies,
    trial_code_fits,
    trial_configured,
    trial_sender,
    trial_sender_for,
    trial_texts_left,
    trial_texts_used,
)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/sms/trial", tags=["sms"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

_CONSOLE_ONLY = "Set up trial texting in the console."
_NOT_AVAILABLE = "Trial texting is not available yet."
_STOPPED = "This phone replied STOP to Hail. Reply START, then try again."
_REJECTED = "Hail could not text this phone. Check the number."
_SEND_FAILED = "Hail could not send the code. Try again."
# The carrier's error for a recipient that replied STOP to the sender.
_STOP_ERROR_CODE = "21610"

_CONSOLE_ONLY_RESPONSE: dict = {
    403: {"description": "Only a signed-in console session can set the phone."}
}


async def _own_sender(
    db: AsyncSession, organization_id: UUID, phone: str
) -> str | None:
    """What the workspace itself texts ``phone`` from, in the order of POST
    /sms with no ``from``: its own sender ID where the country shows one,
    else its number."""
    if shows_sender_id(phone, settings.sender_id_sms_carrier):
        name = customer_sender_id(
            phone,
            await _custom_sender_id(db, organization_id),
            carrier=settings.sender_id_sms_carrier,
        )
        if name is not None:
            return name
    number = await own_texting_number(db, organization_id, phone)
    return number.e164 if number is not None else None


async def _trial_status(
    db: AsyncSession, organization_id: UUID, phone: str | None = None
) -> SmsTrialResponse:
    row = await get_trial_phone(db, organization_id)
    used = await trial_texts_used(db, organization_id)
    left = max(SMS_TRIAL_LIMIT - used, 0)
    sender = (
        await trial_sender_for(db, row.phone_e164)
        if row is not None and row.status == "verified"
        else None
    )
    if sender is not None:
        # Texts to some countries cost more, so fewer are left there.
        left = await trial_texts_left(db, organization_id, row.phone_e164, sender)
    if row is not None:
        phone = row.pending_phone_e164 or row.phone_e164
    own = await _own_sender(db, organization_id, phone) if phone else None
    return SmsTrialResponse(
        configured=await trial_configured(db),
        available=await trial_sender(db) is not None,
        status=row.status if row is not None else "none",
        phone=row.phone_e164 if row is not None else None,
        pending_phone=row.pending_phone_e164 if row is not None else None,
        code_expires_at=row.code_expires_at if row is not None else None,
        texts_used=used,
        texts_limit=used + left,
        texts_left=left,
        own_sender=own,
    )


def _require_console(principal: Principal) -> None:
    if not principal.console_session:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=_CONSOLE_ONLY
        )


async def _reserve_code_abroad(
    db: AsyncSession, principal: Principal, phone: str, sender: TrialSender
) -> None:
    """Count a code outside the US and Canada against the rate limits on
    phone check codes (``hailhq.core.free_codes``) and the daily cost limit
    on trial texts abroad: a text there can cost
    many times more, and signups could each ask for codes to phones that earn
    them money. In its own short transaction, so the lock on codes is never
    held through the carrier call. A code the carrier then refuses stays
    counted."""
    # A customer's code counts apart from the signups' codes, as for phone
    # checks, so a wave of signups never stops it.
    kind = await code_kind(db, principal)
    try:
        async with independent_session_scope() as own:
            if not await trial_code_fits(own, phone, sender):
                await db.rollback()
                raise HTTPException(
                    status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=TRIAL_PAUSED,
                    headers={"Retry-After": "3600"},
                )
            refused = await reserve_code(
                own,
                kind,
                organization_id=principal.organization_id,
                user_id=principal.user_id,
                phone=phone,
                sent_at=datetime.now(UTC),
            )
            await own.commit()
    except FreeCodesBusy:
        await db.rollback()
        raise codes_busy() from None
    if refused is not None:
        await db.rollback()
        # A trial phone is confirmed only by text: no call to offer.
        raise code_limited(refused, call_offered=False)


async def _messaging_service(
    db: AsyncSession, principal: Principal, sender: TrialSender
) -> str | None:
    """The workspace's messaging service for a sender name send, on carriers
    that need one (as ``deliver_sms``). The caller holds the workspace lock."""
    provider = sms_route(sender.provider)
    if sender.id is not None or not provider.sender_id_needs_messaging_service:
        return None
    org_id = principal.organization_id
    return await provider.ensure_messaging_service(
        org_id, await org_messaging_service_sid(db, org_id, sender.provider)
    )


@router.get("", response_model=SmsTrialResponse)
async def get_sms_trial(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    phone: Annotated[
        str | None,
        Query(
            pattern=r"^\+[1-9][0-9]{1,14}$",
            description=(
                "A phone in E.164 to read own_sender for while the workspace "
                "has no trial phone."
            ),
        ),
    ] = None,
) -> SmsTrialResponse:
    """Read the workspace's trial texting status.

    Shows whether trial texting is set up and can send now, the workspace's
    trial phone and its status, and how many trial texts are left.
    """
    return await _trial_status(db, principal.organization_id, phone)


@router.post(
    "/phone",
    response_model=SmsTrialResponse,
    responses={
        **_CONSOLE_ONLY_RESPONSE,
        409: {
            "description": (
                "Trial texting is not available yet, or another workspace uses "
                "this phone."
            )
        },
        422: {
            "description": (
                "The phone is not a mobile number, is in a country Hail cannot "
                "send test texts to, is a Hail number, replied STOP to Hail, "
                "or could not be texted."
            )
        },
        **merge_rate_limited_responses(
            {
                429: {
                    "description": (
                        "The workspace asked for, or the phone got, 5 codes "
                        "in the last 24 hours, or too many codes went out. "
                        "Retry-After gives the wait in seconds."
                    ),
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
                "Hail could not reach the carrier. The code may still arrive "
                "and counts toward the 5 codes."
            )
        },
    },
)
async def start_sms_trial_phone(
    body: SmsTrialPhoneStart,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SmsTrialResponse:
    """Text a 6-digit code to the workspace's own mobile.

    The code expires in 10 minutes. A new code replaces the old one. A
    verified phone keeps getting trial texts until the new phone is
    confirmed; until then the new phone shows as pending_phone. Asking
    again for the verified phone drops the waiting new phone. A
    workspace or a phone gets at most 5 codes in 24 hours. Code texts are
    free, need no credits and do not count as trial texts. Console sessions only.
    """
    _require_console(principal)
    if await trial_sender(db) is None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=_NOT_AVAILABLE
        )
    try:
        issued = await start_phone_proof(
            db,
            principal.organization_id,
            phone=body.phone,
            consent_version=body.consent_version,
            user_id=principal.user_id,
        )
    except (
        PhoneNotValid,
        PhoneIsHailNumber,
        PhoneStopped,
    ) as exc:
        await db.rollback()
        raise unprocessable(str(exc), loc=["body", "phone"], reason=exc.code) from exc
    except PhoneTaken as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CodeBudgetExceeded as exc:
        await db.rollback()
        retry = max(1, math.ceil(exc.retry_after.total_seconds()))
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(retry)},
        ) from exc

    if issued.code is None:
        # Already verified with this phone: nothing to text. Commit drops a
        # new phone that was waiting for its code.
        await db.commit()
        return await _trial_status(db, principal.organization_id)

    # start_phone_proof holds the workspace and phone locks until the commit,
    # so only the send runs between the claim and the commit. Text and audit
    # the phone as stored (canonical), never the request's spelling: the
    # new phone, which may wait beside a verified one.
    phone = issued.phone
    row_id = issued.row.id
    number = await trial_sender_for(db, phone)
    if number is None:
        # Nothing Hail has can text this country.
        await db.rollback()
        exc = PhoneNotReachable(phone)
        raise unprocessable(str(exc), loc=["body", "phone"], reason=exc.code)
    # STOP is answered above (PhoneStopped); this adds the other send checks
    # (suspended texting, do-not-call, blocked prefixes, velocity).
    gate = await check_sms_allowed(db, principal.organization_id, phone)
    if not gate.allowed:
        await db.rollback()
        raise unprocessable(
            gate_words(gate), loc=["body", "phone"], reason="send_blocked"
        )
    # A text from Hail's sender name has no number to reply STOP to.
    opt_out = number.id is not None and takes_replies(phone)
    try:
        messaging_service_sid = await asyncio.wait_for(
            _messaging_service(db, principal, number), timeout=CODE_TEXT_SEND_SECONDS
        )
    except Exception as exc:
        # Nothing was sent: drop the new code, so an earlier one still works
        # and this try counts toward no limit.
        logger.warning(
            "trial code sender setup failed for organization_id=%s",
            principal.organization_id,
            exc_info=True,
        )
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=_SEND_FAILED
        ) from exc
    if not in_us_or_canada(phone):
        await _reserve_code_abroad(db, principal, phone, number)
    send_error: Exception | None = None
    try:
        # Bounded, well under the time ``_code_phones`` counts a code as still
        # being sent. The locks this holds are never kept by a slow carrier.
        result = await asyncio.wait_for(
            sms_route(number.provider).send_sms(
                from_e164=number.e164,
                to_e164=phone,
                body=code_text(issued.code, opt_out=opt_out),
                status_callback_url=None,
                messaging_service_sid=messaging_service_sid,
            ),
            timeout=CODE_TEXT_SEND_SECONDS,
        )
    except Exception as exc:
        # A timeout or a dropped connection may come after the carrier sent
        # the code, so keep the code and its use of the 5: otherwise a script
        # gets unlimited code texts while the carrier is slow.
        logger.warning(
            "trial code send failed for organization_id=%s",
            principal.organization_id,
            exc_info=True,
        )
        send_error = exc
    else:
        if result.error_code is not None or result.status.lower() in {
            "failed",
            "undelivered",
        }:
            # The carrier refused: the code never reached the phone.
            await db.rollback()
            stopped = result.error_code == _STOP_ERROR_CODE
            raise unprocessable(
                _STOPPED if stopped else _REJECTED,
                loc=["body", "phone"],
                reason=PhoneStopped.code if stopped else "carrier_rejected",
            )

    await db.commit()

    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="sms.trial.code_sent",
        resource_type="sms_trial_phone",
        resource_id=row_id,
        payload={"phone": phone},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    if send_error is not None:
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=_SEND_FAILED
        ) from send_error
    return await _trial_status(db, principal.organization_id)


@router.post(
    "/phone/confirm",
    response_model=SmsTrialResponse,
    responses={
        **_CONSOLE_ONLY_RESPONSE,
        409: {
            "description": (
                "Another workspace uses this phone for trial texts. Use a "
                "different phone."
            )
        },
        422: {
            "description": (
                "No code is open, the code expired, or the code is not "
                "correct. After 5 wrong tries, send a new code."
            )
        },
    },
)
async def confirm_sms_trial_phone(
    body: SmsTrialPhoneConfirm,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SmsTrialResponse:
    """Confirm the workspace's trial phone with the texted code.

    On success the phone receives trial texts. Each code allows 5 tries.
    A phone can be the trial phone of only one workspace. Console sessions
    only.
    """
    _require_console(principal)
    try:
        row = await confirm_phone(db, principal.organization_id, body.code)
    except WrongCode as exc:
        # The try count must outlive this request, or a retry loop gets
        # unlimited tries.
        await db.commit()
        raise unprocessable(str(exc), loc=["body", "code"], reason=exc.code) from exc
    except (NoPendingCode, CodeExpired) as exc:
        await db.rollback()
        raise unprocessable(str(exc), loc=["body", "code"], reason=exc.code) from exc
    except PhoneTaken as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    row_id, phone = row.id, row.phone_e164
    await db.commit()

    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="sms.trial.verified",
        resource_type="sms_trial_phone",
        resource_id=row_id,
        payload={"phone": phone},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return await _trial_status(db, principal.organization_id)
