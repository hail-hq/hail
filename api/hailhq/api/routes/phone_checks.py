"""Routes for phone checks: proof the workspace can answer a phone that Hail
forwards or hands calls to.

POST /phone-checks - send a 6-digit code by text or by a short call.
POST /phone-checks/{id}/confirm - check the code.
GET /phone-checks - the workspace's checks.
DELETE /phone-checks/{id} - stop a phone: call flows do not ring it until
a new code is confirmed.

The code reaches only the phone: no Sms row, no Call metadata, no event,
transcript or webhook holds it. The code text goes straight to the carrier;
the code call carries it only in the voicebot's dispatch.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

import phonenumbers
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.check_calls import place_code_call
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.funds import FUNDS_RESPONSES, require_funds
from hailhq.api.numbers import (
    connected_call_number,
    numbers_page,
    resolve_org_number,
)
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.call_flows import numbers_using, recheck_numbers
from hailhq.core.call_trial import trial_code_free
from hailhq.core.carrier_routing import sms_route, sms_route_configured
from hailhq.core.compliance_gate import (
    GateResult,
    check_call_allowed,
    check_channel_suspended,
    check_sms_allowed,
    is_shared_sms_stopped,
)
from hailhq.core.config import settings
from hailhq.core.db import get_session, org_lock
from hailhq.core.free_codes import (
    FreeCodeRefusal,
    FreeCodesBusy,
    FreeKind,
    reserve_free_code,
    trial_code_refusal,
)
from hailhq.core.handover import country_of
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Call, PhoneCheck
from hailhq.core.phone_checks import (
    MAX_OPEN_CODE_CALLS,
    PHONE_CHECK_CALL_META,
    PHONE_CHECK_MAX_DURATION_SECONDS,
    CheckNotFound,
    CodeExpired,
    CodeUndo,
    CodeWrong,
    PhoneIsHailNumber,
    TooManyCodes,
    code_call_retry_after,
    confirm_code,
    issue_code,
    mark_unconfirmed,
    open_code_calls,
    stop_check,
    undo_code,
)
from hailhq.core.plans import active_plan
from hailhq.core.pool import CALL_META_FROM_POOL, claim_pool_number
from hailhq.core.providers.sms.send_errors import send_never_left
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
from hailhq.core.welcome_calls import awaits_proof
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/phone-checks",
    tags=["phone-checks"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

# How long each carrier step of a code text (sender set-up, send) may take
# while the workspace lock is held.
_CODE_TEXT_SEND_SECONDS = 15

_BAD_PHONE = "Enter the phone in E.164, for example +12025550123."
_NOT_SOLD = "Hail cannot send a code to this country. Use a phone in another country."
_NO_TEXT_SENDER = "Texts to this country cannot carry a code. Use a call instead."
_CODE_TEXTS_STOPPED = (
    "This phone asked not to get code texts. Use a call instead, or ask the "
    "person to text START to the number the code came from."
)
_TEXT_REFUSED = "Hail could not text this phone. Check the number, or use a call."
_SEND_FAILED = "Hail could not send the code. Any earlier code still works. Try again."
_NO_CALL_LINE = (
    "Hail could not place the call right now. Try again in a few minutes, or "
    "use a text."
)
_VOICE_SUSPENDED = "Calls are suspended for this workspace. Contact support."
_NOT_SET_UP = (
    "Phone checks are not set up on this server. Contact the server's operator."
)
_FREE_CODES_BUSY = "Hail is busy sending codes. Try again in a minute."
# A refused free trial code with no credits: its 402's Hail-Error-Code and
# text. A cap across every workspace keeps the credits text.
_FREE_CODE_REFUSALS: dict[str, tuple[str, Callable[[], str]]] = {
    "used_up": (
        "free_codes_used_up",
        lambda: (
            "Your free codes are used up. Get a number at "
            f"{numbers_page()} to keep placing test calls."
        ),
    ),
    "phone_today": (
        "free_codes_phone_today",
        lambda: (
            "This phone got its free codes for today. Try another phone, or "
            "try again tomorrow."
        ),
    ),
}
_CALL_RINGING = "A code call is already ringing. Wait for it to end, then try again."
# The compliance gate's findings, in plain words for this route. The gate's
# own texts stay as they are for POST /calls and POST /sms.
_GATE_SUPPRESSED = "This phone asked not to be contacted. Use another phone."
_GATE_DNC = "This phone is on a do-not-call list. Use another phone."
_GATE_BLOCKED = "Hail does not send codes to this kind of number. Use another phone."
_GATE_SMS_SUSPENDED = "Texts are suspended for this workspace. Contact support."
_GATE_VELOCITY = (
    "This workspace sent many texts or calls in a short time. Try again later."
)
_GATE_OTHER = "Hail cannot send a code to this phone. Use another phone."
_US_CA = frozenset({"US", "CA"})

_NOT_FOUND_RESPONSE: dict = {404: {"description": "Phone check not found."}}
_DEFAULT_LIST_LIMIT = 50
_MAX_LIST_LIMIT = 200


def _response(row: PhoneCheck) -> PhoneCheckResponse:
    if row.stopped_at is not None:
        status = "stopped"
    elif row.verified_at is not None:
        status = "verified"
    else:
        status = "pending"
    last = row.send_log[-1] if row.send_log else None
    return PhoneCheckResponse(
        id=row.id,
        phone_e164=row.phone_e164,
        method=row.method,
        status=status,
        last_send=(
            None
            if last is None
            else "unconfirmed" if last.get("unconfirmed") else "sent"
        ),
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


@router.post(
    "",
    status_code=http_status.HTTP_201_CREATED,
    response_model=PhoneCheckResponse,
    responses={
        **FUNDS_RESPONSES,
        402: {
            "description": (
                "The workspace has no credits or plan for this code. When the "
                "code would have been a free trial code, the message names "
                "what ran out and the Hail-Error-Code header says which: "
                "free_codes_used_up (get a number) or free_codes_phone_today "
                "(another phone, or tomorrow)."
            ),
            "headers": {
                "Hail-Error-Code": {
                    "description": (
                        "free_codes_used_up or free_codes_phone_today; absent "
                        "for a plain lack of credits."
                    ),
                    "schema": {"type": "string"},
                }
            },
        },
        403: {
            "description": (
                "The phone asked not to be contacted, is on a do-not-call "
                "list, or is a blocked kind of number, or the workspace cannot "
                "send texts or place calls now."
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
                    "description": (
                        "Too many codes sent, or a code call is already "
                        "ringing. Try again later."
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
                "Hail could not send the code text. Any earlier code still works."
            )
        },
        503: {
            "description": (
                "Hail could not place the code call now, is busy sending "
                "codes (try again in a minute), or phone checks are not set "
                "up on this server."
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
    twice, in `language`, for phones that cannot get texts. It returns
    before the phone rings. If the call fails before the phone can ring,
    and no one has tried the new code yet, the new code is cancelled and
    this send does not count. Any earlier code keeps working.

    The code expires in 10 minutes. A new code replaces the old one. Code
    texts and calls are free, but the workspace needs credits or a plan to
    send one. The first codes to the phone a new user gave for Hail's
    welcome call need neither while that call waits for them, and neither
    do the first codes of a workspace with no number of its own that
    proves its phone for free trial calls. Confirm the code with
    `POST /v1/phone-checks/{id}/confirm`.

    `last_send` is `unconfirmed` when the carrier did not answer in time:
    the code may still arrive. Show the code screen as usual, and offer a
    new code if none comes.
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

    # The welcome call waits for this phone's code, or the workspace proves
    # its phone for free trial calls: Hail pays for that code as it pays for
    # the call.
    free, refusal = await _free_code(db, principal, phone)
    if body.method == "sms":
        return await _send_code_text(
            db, principal, phone, country, welcome=free is not None, refusal=refusal
        )
    return await _send_code_call(
        db,
        principal,
        lk,
        background,
        phone,
        body.language,
        welcome=free is not None,
        refusal=refusal,
    )


async def _trial_code(db: AsyncSession, principal: Principal) -> bool:
    """Whether the workspace would get free trial calls: no number of its
    own that places calls, none on its phone system to name in ``from``,
    and not the operator key (the same rules as POST /calls)."""
    org_id = principal.organization_id
    return (
        principal.auth_kind != "shared"
        and await resolve_org_number(db, org_id, None, capability="voice") is None
        and not await connected_call_number(db, org_id)
    )


async def _free_code(
    db: AsyncSession, principal: Principal, phone: str, *, sent_now: bool = False
) -> tuple[FreeKind | None, FreeCodeRefusal | None]:
    """A code Hail pays for, and why: ``welcome`` to the phone a welcome
    call waits for, ``trial`` to a phone the workspace proves for its free
    trial calls. None: the funds rule applies, with the cap on free codes
    that refused a trial code, if one did. Before the code is issued, a
    trial code also needs room under the caps on free codes, read without
    their lock: a request with none left pays or is refused at once, and
    never waits on that lock. The recount (``sent_now``) leaves the caps
    to ``reserve_free_code``, under the lock."""
    org_id = principal.organization_id
    if await awaits_proof(db, org_id, phone, sent_now=sent_now):
        return "welcome", None
    if not (
        await _trial_code(db, principal) and await trial_code_free(db, org_id, phone)
    ):
        return None, None
    if sent_now:
        return "trial", None
    refusal = await trial_code_refusal(
        db, organization_id=org_id, user_id=principal.user_id, phone=phone
    )
    return (None, refusal) if refusal else ("trial", None)


async def _require_funds(
    db: AsyncSession,
    principal: Principal,
    kind: str,
    phone: str,
    refusal: FreeCodeRefusal | None,
) -> None:
    """The funds rule for a code. A workspace that would have had a free
    trial code, refused by a cap a person can act on, hears that cap and
    its next step, with its code in the ``Hail-Error-Code`` header, instead
    of the credits text. A workspace on a plan keeps the credits text: its
    plan does not cover this code, and a number would not change that."""
    try:
        await require_funds(
            db, principal, None, kind, **({"to": phone} if kind == "text" else {})
        )
    except HTTPException as exc:
        said = _FREE_CODE_REFUSALS.get(refusal) if refusal else None
        if (
            exc.status_code != http_status.HTTP_402_PAYMENT_REQUIRED
            or not said
            or await active_plan(db, principal.organization_id) is not None
        ):
            raise
        code, detail = said
        raise HTTPException(
            status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
            detail=detail(),
            headers={"Hail-Error-Code": code},
        ) from None


def _denied(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=detail)


def _gate_denied(gate: GateResult) -> HTTPException:
    """403 in plain words, read from the gate's findings, not its text."""
    checks = gate.checks
    if checks.get("channel_suspended"):
        detail = _GATE_SMS_SUSPENDED
    elif checks.get("suppression_hit"):
        detail = _GATE_SUPPRESSED
    elif checks.get("national_dnc_hit"):
        detail = _GATE_DNC
    elif checks.get("premium_rate_blocked"):
        detail = _GATE_BLOCKED
    elif "velocity" in checks:
        # The velocity cap runs last: a denial that reached it is the cap.
        detail = _GATE_VELOCITY
    else:
        detail = _GATE_OTHER
    return _denied(detail)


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


async def _free_or_funded(
    db: AsyncSession, principal: Principal, phone: str, kind: str, undo: CodeUndo
) -> None:
    """The recount of a free code, under the locks ``issue_code`` took and
    with this send in the log: parallel requests cannot all pass the check
    made before the locks. A free code then needs room under the caps on
    free codes, counted under the lock on free codes, which also adds its
    row (``reserve_free_code``). Past the free codes, the funds rule
    applies, and a refusal drops this code and its send. The caller commits
    before any carrier call, which ends every lock."""
    free, refusal = await _free_code(db, principal, phone, sent_now=True)
    if free is not None:
        try:
            refusal = await reserve_free_code(
                db,
                free,
                organization_id=principal.organization_id,
                user_id=principal.user_id,
                phone=phone,
                sent_at=datetime.fromisoformat(undo.sent_at),
            )
            if refusal is None:
                return
        except FreeCodesBusy:
            await db.rollback()
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_FREE_CODES_BUSY,
                headers={"Retry-After": "60"},
            ) from None
    try:
        await _require_funds(db, principal, kind, phone, refusal)
    except HTTPException:
        await db.rollback()
        raise


async def _send_code_text(
    db: AsyncSession,
    principal: Principal,
    phone: str,
    country: str | None,
    *,
    welcome: bool = False,
    refusal: FreeCodeRefusal | None = None,
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    # The sender: the HAIL sender name where the carrier allows it, else
    # Hail's shared US number for US and Canada phones.
    carrier = settings.sender_id_sms_carrier
    resolution = resolve_sender(phone, None, carrier=carrier)
    if resolution.kind == "alphanumeric" and sms_route_configured(carrier):
        from_e164, provider_name, opt_out = resolution.sender_id, carrier, False
    elif (
        country in _US_CA
        and (shared := await trial_sender(db)) is not None
        and sms_route_configured(shared.provider)
    ):
        from_e164, provider_name, opt_out = shared.e164, shared.provider, True
    else:
        raise unprocessable(_NO_TEXT_SENDER, loc=["body", "method"])
    if opt_out and await is_shared_sms_stopped(db, phone):
        raise _denied(_CODE_TEXTS_STOPPED)

    gate = await check_sms_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _gate_denied(gate)
    # Free, but only for a paying workspace (credits, or a plan whose texts
    # cover this phone): a free signup must not make Hail send codes. The
    # welcome call's own phone is the one exception.
    if not welcome:
        await _require_funds(db, principal, "text", phone, refusal)

    row, code, undo = await _issue(db, org_id, phone, "sms")
    if welcome:
        await _free_or_funded(db, principal, phone, "text", undo)
    # The send and its count are kept before any carrier call: this ends
    # the workspace, phone and free code locks, so a slow carrier holds up
    # no one. A send that never left is taken back in a new transaction.
    await db.commit()

    async def drop_send() -> None:
        # The check's id was never handed out: a row made for this send
        # goes too.
        await db.rollback()
        await undo_code(db, org_id, undo, drop_new_row=True)
        await db.commit()

    try:
        provider = sms_route(provider_name)
        messaging_service_sid = None
        if resolution.kind == "alphanumeric" and (
            provider.sender_id_needs_messaging_service
        ):
            # As deliver_sms: a sender-name send names the workspace's
            # messaging service, set up under the workspace lock. Bounded
            # like the send below. A late finish leaves one service, found
            # by name on the next send.
            await org_lock(db, org_id)
            existing_sid = await org_messaging_service_sid(db, org_id, provider_name)
            messaging_service_sid = await asyncio.wait_for(
                provider.ensure_messaging_service(org_id, existing_sid),
                timeout=_CODE_TEXT_SEND_SECONDS,
            )
            await db.commit()
    except Exception as exc:
        # Nothing sent yet: drop the code and its send.
        logger.warning(
            "phone check sender setup failed for organization_id=%s (%s)",
            org_id,
            type(exc).__name__,
        )
        await drop_send()
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=_SEND_FAILED
        ) from None

    unconfirmed = False
    try:
        # Bounded, so the person gets an answer. A timeout is an unknown
        # outcome: the code and its send are kept.
        result = await asyncio.wait_for(
            provider.send_sms(
                from_e164=from_e164,
                to_e164=phone,
                body=_code_text(code, opt_out=opt_out),
                status_callback_url=None,
                **(
                    {"messaging_service_sid": messaging_service_sid}
                    if messaging_service_sid
                    else {}
                ),
            ),
            timeout=_CODE_TEXT_SEND_SECONDS,
        )
    except Exception as exc:
        # The type only: an error text may hold the message body.
        logger.warning(
            "phone check code send failed for organization_id=%s (%s)",
            org_id,
            type(exc).__name__,
        )
        if send_never_left(exc):
            # The text never left: drop the new code and its send, so the
            # previous code still works and the send does not count.
            await drop_send()
            raise HTTPException(
                status_code=http_status.HTTP_502_BAD_GATEWAY, detail=_SEND_FAILED
            ) from None
        # A timeout may come after the carrier sent the code: keep the code
        # and its send, or a script gets unlimited code texts.
        unconfirmed = True
    else:
        if result.error_code is not None or result.status.lower() in {
            "failed",
            "undelivered",
        }:
            # The carrier refused: the code never reached the phone.
            await drop_send()
            raise unprocessable(_TEXT_REFUSED, loc=["body", "phone_e164"])

    if unconfirmed:
        # The code may still arrive: answer with the check so the person can
        # type it, and say the send is not confirmed. Code texts are free.
        await mark_unconfirmed(db, org_id, undo)
    # Committed before the send: read the row as it is now.
    await db.refresh(row)
    response = _response(row)
    await db.commit()
    return response


async def _send_code_call(
    db: AsyncSession,
    principal: Principal,
    lk: LiveKitClient | None,
    background: BackgroundTasks,
    phone: str,
    language: str,
    *,
    welcome: bool = False,
    refusal: FreeCodeRefusal | None = None,
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    # The call gate has no suspension check: POST /calls blocks a suspended
    # workspace elsewhere.
    if await check_channel_suspended(db, org_id, "voice"):
        raise _denied(_VOICE_SUSPENDED)
    gate = await check_call_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _gate_denied(gate)
    # Free, but only for a paying workspace, as for code texts.
    if not welcome:
        await _require_funds(db, principal, "call", phone, refusal)
    if lk is None:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP
        )

    row, code, undo = await _issue(db, org_id, phone, "call")
    # Under the workspace lock issue_code took. Each code call holds a
    # shared pool line and an unanswered one costs nothing, so a workspace
    # rings one phone at a time. Code calls stay out of the plan's
    # live-call count: a workspace at its limit can still check a phone.
    if await open_code_calls(db, org_id) >= MAX_OPEN_CODE_CALLS:
        retry_after = await code_call_retry_after(db, org_id)
        # Neither the code nor its send counts.
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail=_CALL_RINGING,
            headers={"Retry-After": str(retry_after)},
        )
    pool = await claim_pool_number(db, capability="voice")
    if pool is None:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NO_CALL_LINE
        )
    # The lock on free codes comes last, and the commit before the dial
    # ends it.
    if welcome:
        await _free_or_funded(db, principal, phone, "call", undo)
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
            # Phone check codes are free.
            CALL_META_BILLED: False,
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
        place_code_call, lk, call.id, org_id, pool.id, phone, code, language, undo
    )
    return response


@router.post(
    "/{check_id}/confirm",
    response_model=PhoneCheckResponse,
    responses={
        **_NOT_FOUND_RESPONSE,
        422: {
            "description": (
                "The code is wrong (the message says how many tries are "
                "left), or it expired. Ask for a new code."
            )
        },
    },
)
async def confirm_phone_check(
    check_id: UUID,
    body: PhoneCheckConfirm,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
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
    await _recheck_numbers_ringing(db, lk, principal.organization_id, response)
    return response


@router.get("", response_model=PhoneCheckListResponse)
async def list_phone_checks(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
) -> PhoneCheckListResponse:
    """List the workspace's phone checks, newest first.

    Cursor-paginated: pass the returned next_cursor to fetch the next page;
    a null next_cursor means there are no more results.
    """
    rows, next_cursor = await fetch_cursor_page(
        db,
        select(PhoneCheck).where(
            PhoneCheck.organization_id == principal.organization_id
        ),
        PhoneCheck.created_at,
        PhoneCheck.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )
    return PhoneCheckListResponse(
        items=[_response(r) for r in rows], next_cursor=next_cursor
    )


@router.delete(
    "/{check_id}",
    response_model=PhoneCheckResponse,
    responses=_NOT_FOUND_RESPONSE,
)
async def stop_phone_check(
    check_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> PhoneCheckResponse:
    """Stop a phone: call flows do not ring it until a new code is
    confirmed. Any open code ends.

    A number whose call flow can no longer answer without this phone stops
    taking calls."""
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
    await _recheck_numbers_ringing(db, lk, principal.organization_id, response)
    return response


async def _recheck_numbers_ringing(
    db: AsyncSession,
    lk: LiveKitClient | None,
    org_id: UUID,
    check: PhoneCheckResponse,
) -> None:
    """Re-check inbound registration for the workspace's numbers whose call
    flow rings this phone: a stop can leave a flow no one to ring, a
    confirm can give it one again. Last in the route: it commits."""
    number_ids = await numbers_using(
        db, organization_id=org_id, phone_e164=check.phone_e164
    )
    await recheck_numbers(db, lk, number_ids)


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
