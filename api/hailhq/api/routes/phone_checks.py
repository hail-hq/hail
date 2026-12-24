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
import math
from datetime import datetime
from typing import Annotated
from uuid import UUID

import phonenumbers
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi import status as http_status
from hailhq.api.agent_gate import RATE_LIMITED_RESPONSES, require_agent_send_allowed
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.check_calls import place_code_call
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.numbers import connected_call_number, resolve_org_number
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.call_flows import numbers_using, recheck_numbers
from hailhq.core.carrier_routing import sms_route, sms_route_configured
from hailhq.core.compliance_gate import (
    GateResult,
    check_call_allowed,
    check_channel_suspended,
    check_sms_allowed,
    is_shared_sms_stopped,
)
from hailhq.core.config import settings
from hailhq.core.db import (
    background_context,
    get_session,
    org_lock,
    session_scope,
)
from hailhq.core.free_codes import (
    CodeKind,
    CodeLimit,
    CodeMethod,
    FreeCodesBusy,
    code_limit,
    reserve_code,
)
from hailhq.core.handover import country_of
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Call, PhoneCheck
from hailhq.core.phone_checks import (
    MAX_OPEN_CODE_CALLS,
    PHONE_CHECK_CALL_META,
    PHONE_CHECK_MAX_DURATION_SECONDS,
    PHONE_CHECK_TRIAL_CALL_META,
    CheckNotFound,
    CodeExpired,
    CodeUndo,
    CodeWrong,
    PhoneIsHailNumber,
    code_call_retry_after,
    confirm_code,
    issue_code,
    mark_unconfirmed,
    open_code_calls,
    stop_check,
    trial_code_line_free,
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
CODE_TEXT_SEND_SECONDS = 15

_BAD_PHONE = "Enter the phone in E.164, for example +12025550123."
_NO_SUCH_PHONE = (
    "Hail cannot reach this phone number. Check the number, or use another phone."
)
_PHONE_TYPE = (
    "Hail does not send codes to this kind of number. Use a mobile or "
    "landline phone."
)
_NOT_SOLD = "Hail cannot send a code to this country. Use a phone in another country."
_NO_TEXT_SENDER = "Texts to this country cannot carry a code. Use a call instead."
_CODE_TEXTS_STOPPED = (
    "This phone asked not to get code texts. Use a call instead, or ask the "
    "person to text START to the number the code came from."
)
_TEXT_REFUSED = "Hail could not text this phone. Check the number, or use a call."
_SEND_FAILED = "Hail could not send the code. Any earlier code still works. Try again."
# The send could not be undone (someone tried a code meanwhile, or a newer
# code was sent): the earlier code no longer works.
_SEND_FAILED_NEW_CODE = "Hail could not send the code. Ask for a new code."
_NO_CALL_LINE = (
    "Hail could not place the call right now. Try again in a few minutes, or "
    "use a text."
)
_VOICE_SUSPENDED = "Calls are suspended for this workspace. Contact support."
_NOT_SET_UP = (
    "Phone checks are not set up on this server. Contact the server's operator."
)
_FREE_CODES_BUSY = "Hail is busy sending codes. Try again in a minute."
# A code a rate limit refused: its 429's Hail-Error-Code and text, by the
# limit's scope. {wait} is the Retry-After in words.
_CODE_LIMITS: dict[str, tuple[str, str]] = {
    "phone": (
        "code_limit_phone",
        (
            "This phone got many codes in a short time. Try again in "
            "{wait}, or use another phone."
        ),
    ),
    "sender_phone": (
        "code_limit_phone",
        (
            "You sent many codes to this phone in a short time. Try again in "
            "{wait}, or use another phone."
        ),
    ),
    "workspace": (
        "code_limit_workspace",
        "Your workspace sent many codes in a short time. Try again in {wait}.",
    ),
    "person": (
        "code_limit_person",
        "You asked for many codes in a short time. Try again in {wait}.",
    ),
    "country": (
        "code_limit_all",
        "Many codes went to this country in a short time. Try again in {wait}.",
    ),
    "all": (
        "code_limit_all",
        "Many workspaces asked for codes in a short time. Try again in {wait}.",
    ),
    "off": (
        "code_limit_all",
        "Hail cannot send a code right now. Try again in {wait}.",
    ),
}
# A limit on the code texts the carrier refused: it stops only texts.
_CODE_TEXTS_REFUSED = (
    "Code texts failed many times in a short time. Try again "
    "in {wait}, or get the code by call."
)
_CODE_TEXTS_REFUSED_NO_CALL = (
    "Code texts failed many times in a short time. Try again " "in {wait}."
)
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
# Phones a person answers. Premium-rate, shared-cost, personal (UK 070),
# pager, voicemail-only and unknown numbers never get a code: they can bill
# the caller or reach no person.
_PERSONAL_PHONES = frozenset(
    {
        phonenumbers.PhoneNumberType.MOBILE,
        phonenumbers.PhoneNumberType.FIXED_LINE,
        phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE,
        phonenumbers.PhoneNumberType.VOIP,
    }
)
# A business's support or main number: only a customer has one to check.
_BUSINESS_PHONES = frozenset(
    {phonenumbers.PhoneNumberType.TOLL_FREE, phonenumbers.PhoneNumberType.UAN}
)
_PHONE_TYPES: dict[CodeKind, frozenset[int]] = {
    "trial": _PERSONAL_PHONES,
    "number": _PERSONAL_PHONES | _BUSINESS_PHONES,
}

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


def _normalize(phone: str, kind: CodeKind) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"]) from None
    if not phonenumbers.is_possible_number(parsed):
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    # The right length, but in no range a carrier assigns.
    if not phonenumbers.is_valid_number(parsed):
        raise unprocessable(_NO_SUCH_PHONE, loc=["body", "phone_e164"])
    if phonenumbers.number_type(parsed) not in _PHONE_TYPES[kind]:
        raise unprocessable(_PHONE_TYPE, loc=["body", "phone_e164"])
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
        403: {
            "description": (
                "The phone asked not to be contacted, is on a do-not-call "
                "list, or is a blocked kind of number, or the workspace cannot "
                "send texts or place calls now."
            )
        },
        422: {
            "description": (
                "The phone is not a valid number, is a kind of number Hail "
                "does not send codes to, is a Hail number, is in a country "
                "Hail does not serve, could not be texted, or a text cannot "
                "carry a code there (use a call)."
            )
        },
        **merge_rate_limited_responses(
            {
                429: {
                    "description": (
                        "Too many codes went to this phone, or from this "
                        "workspace, this person, or all workspaces together, "
                        "in all or to one country. "
                        "Or a code call is still "
                        "ringing. For a rate limit, Retry-After gives the "
                        "wait in seconds and Hail-Error-Code names the "
                        "limit: code_limit_phone, code_limit_workspace, "
                        "code_limit_person or code_limit_all. For "
                        "code_limit_phone, another phone works now."
                    ),
                    "headers": {
                        "Retry-After": {
                            "description": "Seconds until a new code can be sent.",
                            "schema": {"type": "integer"},
                        },
                        "Hail-Error-Code": {
                            "description": (
                                "The rate limit that refused the code; "
                                "absent while a code call is ringing."
                            ),
                            "schema": {"type": "string"},
                        },
                    },
                }
            },
            RATE_LIMITED_RESPONSES,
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
    texts and calls are free and need no credits or plan. Hail limits how
    many codes go to one phone, how many one workspace or person sends, and
    how many go out across all workspaces, over an hour and over a day. Past
    a limit, the `429` says when to try again, and `Retry-After` gives the
    wait in seconds. A `429` also comes while a code call is still ringing.
    Confirm the code with `POST /v1/phone-checks/{id}/confirm`.

    `last_send` is `unconfirmed` when the carrier did not answer in time:
    the code may still arrive. Show the code screen as usual, and offer a
    new code if none comes.
    """
    kind = await code_kind(db, principal)
    phone = _normalize(body.phone_e164, kind)
    country = country_of(phone)
    try:
        sold = country is not None and sells_in(country)
    except Exception:  # e.g. a missing catalog file
        logger.warning("catalog unreadable for a phone check", exc_info=True)
        sold = False
    if not sold:
        raise unprocessable(_NOT_SOLD, loc=["body", "phone_e164"])

    # Every code is free; a rate limit refuses at once, before a code is
    # issued, and never waits on the lock on codes.
    if refused := await code_limit(
        db,
        kind,
        organization_id=principal.organization_id,
        user_id=principal.user_id,
        phone=phone,
        method=body.method,
    ):
        raise code_limited(refused)
    if body.method == "sms":
        return await _send_code_text(db, principal, phone, country, kind)
    return await _send_code_call(
        db, principal, lk, background, phone, body.language, kind
    )


async def code_kind(db: AsyncSession, principal: Principal) -> CodeKind:
    """``trial`` for a workspace trying Hail: no number of its own that
    places calls, none on its phone system to name in ``from``, and not the
    operator key (the same rules as POST /calls for free trial calls), and
    no plan. ``number`` otherwise. Credits alone do not count: they can be
    free. No code needs any of these: only the size of the rate limits
    depends on them."""
    org_id = principal.organization_id
    trial = (
        principal.auth_kind != "shared"
        and await resolve_org_number(db, org_id, None, capability="voice") is None
        and not await connected_call_number(db, org_id)
        and await active_plan(db, org_id) is None
    )
    return "trial" if trial else "number"


def _wait_words(seconds: int) -> str:
    """A Retry-After in words, rounded up: "a minute", "12 minutes", "an
    hour", "3 hours"."""
    if seconds <= 60:
        return "a minute"
    if seconds < 3600:
        return f"{math.ceil(seconds / 60)} minutes"
    if seconds <= 3600:
        return "an hour"
    return f"{math.ceil(seconds / 3600)} hours"


def code_limited(refused: CodeLimit, *, call_offered: bool = True) -> HTTPException:
    """429 for a code a rate limit refused: when to try again, in the text
    and in Retry-After, and the limit in Hail-Error-Code. A limit on refused
    code texts stops only texts: the text offers a call when the caller has
    one (``call_offered``)."""
    code, detail = _CODE_LIMITS[refused.scope]
    if refused.refused:
        detail = _CODE_TEXTS_REFUSED if call_offered else _CODE_TEXTS_REFUSED_NO_CALL
    return HTTPException(
        status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail.format(wait=_wait_words(refused.retry_after)),
        headers={"Retry-After": str(refused.retry_after), "Hail-Error-Code": code},
    )


def codes_busy() -> HTTPException:
    """503 for a code that waited too long for the lock on codes."""
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=_FREE_CODES_BUSY,
        headers={"Retry-After": "60"},
    )


def _denied(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=detail)


def gate_words(gate: GateResult) -> str:
    """Why the gate refused a code, in plain words, read from its findings,
    not its text."""
    checks = gate.checks
    if checks.get("channel_suspended"):
        return _GATE_SMS_SUSPENDED
    if checks.get("suppression_hit"):
        return _GATE_SUPPRESSED
    if checks.get("national_dnc_hit"):
        return _GATE_DNC
    if checks.get("premium_rate_blocked"):
        return _GATE_BLOCKED
    if "velocity" in checks:
        # The velocity cap runs last: a denial that reached it is the cap.
        return _GATE_VELOCITY
    return _GATE_OTHER


def _gate_denied(gate: GateResult) -> HTTPException:
    return _denied(gate_words(gate))


async def _issue(db: AsyncSession, org_id: UUID, phone: str, method: str):
    try:
        return await issue_code(db, org_id, phone, method)
    except PhoneIsHailNumber as exc:
        await db.rollback()
        raise unprocessable(str(exc), loc=["body", "phone_e164"]) from exc
    except SecretKeyMissing as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP
        ) from exc


async def _reserve(
    db: AsyncSession,
    principal: Principal,
    phone: str,
    kind: CodeKind,
    undo: CodeUndo,
    method: CodeMethod,
) -> None:
    """Count the rate limits on codes again, under the locks ``issue_code``
    took and the lock on codes, and add this code's row
    (``reserve_code``): parallel requests cannot all pass the check made
    before the locks. A refusal drops this code and its send. The caller
    commits before any carrier call, which ends every lock."""
    try:
        refused = await reserve_code(
            db,
            kind,
            organization_id=principal.organization_id,
            user_id=principal.user_id,
            phone=phone,
            sent_at=datetime.fromisoformat(undo.sent_at),
            method=method,
        )
    except FreeCodesBusy:
        await db.rollback()
        raise codes_busy() from None
    if refused is not None:
        await db.rollback()
        raise code_limited(refused)


async def _send_code_text(
    db: AsyncSession,
    principal: Principal,
    phone: str,
    country: str | None,
    kind: CodeKind,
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
    # Codes write no Sms or billed Call row, so the caps on an agent-origin
    # workspace count them here: every attempt, as for its other sends.
    await require_agent_send_allowed(db, principal, "sms", [phone])
    row, code, undo = await _issue(db, org_id, phone, "sms")
    await _reserve(db, principal, phone, kind, undo, "sms")
    # The send and its count are kept before any carrier call: this ends
    # the workspace, phone and code locks, so a slow carrier holds up
    # no one. A send that never left is taken back in a new transaction.
    await db.commit()

    async def drop_send(*, refused: bool = False) -> str:
        # The check's id was never handed out: a row made for this send
        # goes too. Returns the message for a failed send: no lock is held
        # through the carrier, so a confirm try or a newer code can come
        # first, and then the earlier code no longer works.
        await db.rollback()
        undone = await undo_code(db, org_id, undo, drop_new_row=True, refused=refused)
        await db.commit()
        return _SEND_FAILED if undone else _SEND_FAILED_NEW_CODE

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
                timeout=CODE_TEXT_SEND_SECONDS,
            )
            await db.commit()
    except asyncio.CancelledError:
        # Nothing sent yet. In its own task and session: this request's
        # session closes as the cancel goes on.
        task = asyncio.create_task(
            _undo_cancelled_send(org_id, undo),
            name=f"phone-check-undo-{undo.check_id}",
            context=background_context(),
        )
        _undo_tasks.add(task)
        task.add_done_callback(_undo_tasks.discard)
        raise
    except Exception as exc:
        # Nothing sent yet: drop the code and its send.
        logger.warning(
            "phone check sender setup failed for organization_id=%s (%s)",
            org_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=await drop_send()
        ) from None

    unconfirmed = False
    try:
        # Bounded, so the person gets an answer. A timeout is an unknown
        # outcome: the code and its send are kept. So is a cancel here, or
        # dropping the connection mid-send would give uncounted codes.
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
            timeout=CODE_TEXT_SEND_SECONDS,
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
            # previous code still works and the send does not count. The
            # carriers' adapters return a refusal of the phone as a failed
            # result, so what is raised here is about Hail's own side.
            raise HTTPException(
                status_code=http_status.HTTP_502_BAD_GATEWAY, detail=await drop_send()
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
            await drop_send(refused=True)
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


# Undo tasks of cancelled code texts, kept so none is collected mid-run.
_undo_tasks: set[asyncio.Task] = set()


async def _undo_cancelled_send(org_id: UUID, undo: CodeUndo) -> None:
    """Undo a cancelled code text that never left. Waits for the cancelled
    request's workspace lock to end. A failure is logged: the code then
    stays, as after a confirm try."""
    try:
        async with session_scope() as db:
            await undo_code(db, org_id, undo, drop_new_row=True)
            await db.commit()
    except Exception as exc:
        logger.warning(
            "could not undo a cancelled code text for organization_id=%s (%s)",
            org_id,
            type(exc).__name__,
        )


async def _send_code_call(
    db: AsyncSession,
    principal: Principal,
    lk: LiveKitClient | None,
    background: BackgroundTasks,
    phone: str,
    language: str,
    kind: CodeKind,
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    # The call gate has no suspension check: POST /calls blocks a suspended
    # workspace elsewhere.
    if await check_channel_suspended(db, org_id, "voice"):
        raise _denied(_VOICE_SUSPENDED)
    gate = await check_call_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _gate_denied(gate)
    await require_agent_send_allowed(db, principal, "voice", [phone])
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
    # Signups' code calls hold few pool lines, and never a carrier's last.
    trial = kind == "trial"
    pool = None
    if not trial or await trial_code_line_free(db):
        pool = await claim_pool_number(
            db, capability="voice", preserve_voice_capacity=trial
        )
    if pool is None:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NO_CALL_LINE
        )
    # The lock on codes comes last, and the commit before the dial ends it.
    await _reserve(db, principal, phone, kind, undo, "call")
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
            **({PHONE_CHECK_TRIAL_CALL_META: True} if trial else {}),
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
    # The lock flow saves take: a save in progress commits first, so the
    # lookup sees its flow.
    await org_lock(db, org_id)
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
