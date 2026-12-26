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
from hailhq.core.code_methods import (
    CallReach,
    call_cost_micros,
    call_reach,
    offered_methods,
)
from hailhq.core.compliance_gate import (
    GateResult,
    check_call_allowed,
    check_channel_suspended,
    check_sms_allowed,
    is_shared_sms_stopped,
    is_suppressed,
)
from hailhq.core.config import settings
from hailhq.core.db import get_session, org_lock
from hailhq.core.free_codes import (
    CodeKind,
    CodeLimit,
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
    CheckNotFound,
    CodeExpired,
    CodeUndo,
    CodeWrong,
    PhoneIsHailNumber,
    code_call_retry_after,
    confirm_code,
    is_hail_number,
    issue_code,
    last_code_call_status,
    last_send,
    mark_unconfirmed,
    open_code_calls,
    stop_check,
    undo_code,
)
from hailhq.core.plans import active_plan
from hailhq.core.pool import CALL_META_FROM_POOL, claim_pool_number
from hailhq.core.providers.sms.send_errors import send_never_left
from hailhq.core.schemas import (
    CodeCallState,
    CodeMethod,
    PhoneCheckConfirm,
    PhoneCheckCreate,
    PhoneCheckListResponse,
    PhoneCheckResponse,
)
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.sender_id import resolve_sender
from hailhq.core.sms_failures import sms_failure_reason
from hailhq.core.sms_reach import number_can_text
from hailhq.core.sms_setup import org_messaging_service_sid
from hailhq.core.sms_trial import (
    SenderName,
    TrialSender,
    free_text_can_reach,
    in_us_or_canada,
    listed_segment_cost_micros,
    takes_replies,
    trial_code_fits,
    trial_paused,
    trial_sender,
)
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
_NO_COUNTRY = "Check codes cannot be texted or called to phones in this country."
_NO_TEXT_SENDER = "Texts to this country cannot carry a code. Use a call instead."
_TEXTS_PAUSED = "Code texts to this country are paused for now. Use a call instead."
_CODE_TEXTS_STOPPED = (
    "This phone asked not to get code texts. Use a call instead, or ask the "
    "person to text START to the number the code came from."
)
_TEXT_REFUSED = "The text did not reach this phone. Check the number, or use a call."
# The same refusals when no call can reach the phone either: the reason stays,
# without the call. A refusal about the country itself gets _NO_COUNTRY.
_TEXTS_PAUSED_NO_CALL = (
    "Code texts to this country are paused for now. Try again later."
)
_CODE_TEXTS_STOPPED_NO_CALL = (
    "This phone asked not to get code texts. Ask the person to text START to "
    "the number the code came from."
)
# Given before any text is sent: a phone abroad that is not a mobile gets no code text.
_NOT_MOBILE_NO_CALL = (
    "Code texts go to mobile phones only. Check the number, or use a mobile phone."
)
# A carrier code outside the country table may also be a fault on the
# sender's side: "try again later" keeps a next step that is true for those.
_CARRIER_REFUSED_NO_CALL = (
    "The text did not reach this phone. Check the number, or try again later."
)
_CALL_BLOCKED = "Calls to this country cannot carry a code. Use a text instead."
_SEND_FAILED = "The code was not sent. Any earlier code still works. Try again."
_NO_CALL_LINE = (
    "All lines are busy right now. Try again in a few minutes, or " "use a text."
)
_VOICE_SUSPENDED = "Calls are suspended for this workspace. Contact support."
_NOT_SET_UP = (
    "Phone checks are not set up on this server. Contact the server's operator."
)
_FREE_CODES_BUSY = "Many codes are going out right now. Try again in a minute."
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
    "all": (
        "code_limit_all",
        "Many workspaces asked for codes in a short time. Try again in {wait}.",
    ),
}
_CALL_RINGING = "A code call is already ringing. Wait for it to end, then try again."
# The compliance gate's findings, in plain words for this route. The gate's
# own texts stay as they are for POST /calls and POST /sms.
_GATE_SUPPRESSED = "This phone asked not to be contacted. Use another phone."
_GATE_DNC = "This phone is on a do-not-call list. Use another phone."
_GATE_BLOCKED = "This kind of number cannot get a check code. Use another phone."
_GATE_SMS_SUSPENDED = "Texts are suspended for this workspace. Contact support."
_GATE_VELOCITY = (
    "This workspace sent many texts or calls in a short time. Try again later."
)
_GATE_OTHER = "This phone cannot get a check code. Use another phone."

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
    last = last_send(row)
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


async def _code_costs(
    db: AsyncSession, phone: str, reach: CallReach
) -> dict[CodeMethod, int | None]:
    """The most one code to ``phone`` costs by each method that reaches it,
    a text first. None: no price is listed."""
    costs: dict[CodeMethod, int | None] = {}
    sender = await _code_sender(db, phone) if free_text_can_reach(phone) else None
    if (
        sender is not None
        and not (sender.id is not None and await is_shared_sms_stopped(db, phone))
        and not await trial_paused(db, phone, sender)
    ):
        costs["sms"] = listed_segment_cost_micros(phone, sender.provider)
    if reach.lines:
        costs["call"] = await call_cost_micros(reach, phone)
    return costs


# The compliance gate's channel for each method.
_CHANNELS: dict[CodeMethod, str] = {"sms": "sms", "call": "voice"}


async def _methods(
    db: AsyncSession, org_id: UUID, phone: str, costs: dict[CodeMethod, int | None]
) -> list[CodeMethod]:
    """Which methods to offer: never one the compliance gate refuses because
    the workspace's channel is suspended or the phone opted out of it."""
    open_costs = {
        method: cost
        for method, cost in costs.items()
        if not await check_channel_suspended(db, org_id, _CHANNELS[method])
        and not await is_suppressed(db, org_id, phone, _CHANNELS[method])
    }
    return offered_methods(open_costs)


# ``calls.status`` of a code call that ended, as ``last_call``.
_CALL_STATES: dict[str, CodeCallState] = {
    "completed": "answered",
    "no_answer": "not_answered",
    "busy": "not_answered",
    "failed": "failed",
    "canceled": "failed",
}


async def _detail(
    db: AsyncSession, row: PhoneCheck, methods: list[CodeMethod]
) -> PhoneCheckResponse:
    """The check with the fields only a start and a read of one check fill."""
    status = await last_code_call_status(db, row)
    return _response(row).model_copy(
        update={
            "methods": methods,
            "last_call": _CALL_STATES.get(status, "ringing") if status else None,
        }
    )


def _normalize(phone: str) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"]) from None
    if not phonenumbers.is_possible_number(parsed):
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _sold(phone: str) -> bool:
    """Whether Hail sends codes to the phone's country."""
    country = country_of(phone)
    try:
        return country is not None and sells_in(country)
    except Exception:  # e.g. a missing catalog file
        logger.warning("catalog unreadable for a phone check", exc_info=True)
        return False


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
                "The phone is not a valid number, is a Hail number, is in a "
                "country Hail does not serve, or could not be texted. An "
                "error on `method` means that method cannot carry the code to "
                "this phone now: send it with the other one. An error on "
                "`phone_e164` means no code can reach the phone."
            )
        },
        **merge_rate_limited_responses(
            {
                429: {
                    "description": (
                        "Too many codes went to this phone, or from this "
                        "workspace, this person, or all workspaces together. "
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
            GENERAL_RATE_LIMITED_RESPONSES,
        ),
        502: {
            "description": ("The code text was not sent. Any earlier code still works.")
        },
        503: {
            "description": (
                "All call lines are busy, many codes are going out right now "
                "(try again in a minute), or phone checks are not set up on "
                "this server."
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
    any earlier code keeps working. While the call is on, read the check
    with `GET /v1/phone-checks/{id}`: `last_call` says how it ended.

    `methods` lists how to offer the next code: a text, a call, or both.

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
    phone = _normalize(body.phone_e164)
    if not _sold(phone):
        raise unprocessable(_NO_COUNTRY, loc=["body", "phone_e164"])

    # Every code is free; a rate limit refuses at once, before a code is
    # issued, and never waits on the lock on codes.
    kind = await code_kind(db, principal)
    if refused := await code_limit(
        db,
        kind,
        organization_id=principal.organization_id,
        user_id=principal.user_id,
        phone=phone,
    ):
        raise code_limited(refused)
    # Read before anything is sent: a failure here loses no code.
    reach = await call_reach(db, phone)
    costs = await _code_costs(db, phone, reach)
    methods = await _methods(db, principal.organization_id, phone, costs)
    if body.method == "sms":
        return await _send_code_text(db, principal, phone, kind, reach, methods)
    if reach.refused:
        # Not ``costs``: the gate can still refuse a text to this phone.
        if "sms" in methods:
            raise unprocessable(_CALL_BLOCKED, loc=["body", "method"])
        raise unprocessable(_NO_COUNTRY, loc=["body", "phone_e164"])
    return await _send_code_call(
        db, principal, lk, background, phone, body.language, kind, reach, methods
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


def code_limited(refused: CodeLimit) -> HTTPException:
    """429 for a code a rate limit refused: when to try again, in the text
    and in Retry-After, and the limit in Hail-Error-Code."""
    code, detail = _CODE_LIMITS[refused.scope]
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
    db: AsyncSession, principal: Principal, phone: str, kind: CodeKind, undo: CodeUndo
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
        )
    except FreeCodesBusy:
        await db.rollback()
        raise codes_busy() from None
    if refused is not None:
        await db.rollback()
        raise code_limited(refused)


async def _code_sender(db: AsyncSession, phone: str) -> TrialSender | None:
    """What a code text to ``phone`` goes out from: the HAIL sender name where
    the carrier shows it, else Hail's shared US number where it can text the
    country. None: no text can carry a code there."""
    carrier = settings.sender_id_sms_carrier
    name = resolve_sender(phone, None, carrier=carrier).sender_id
    if name is not None and sms_route_configured(carrier):
        return SenderName(e164=name, provider=carrier)
    shared = await trial_sender(db)
    if (
        shared is not None
        and sms_route_configured(shared.provider)
        and number_can_text(shared.provider, shared.country_code, phone)
    ):
        return shared
    return None


def _no_text(detail: str, reach: CallReach, no_call: str) -> HTTPException:
    """422 for a phone no text can carry a code to: ``detail`` on ``method``,
    or ``no_call`` on the phone when a call cannot reach it either."""
    if reach.refused:
        return unprocessable(no_call, loc=["body", "phone_e164"])
    return unprocessable(detail, loc=["body", "method"])


async def _send_code_text(
    db: AsyncSession,
    principal: Principal,
    phone: str,
    kind: CodeKind,
    reach: CallReach,
    methods: list[CodeMethod],
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    if not free_text_can_reach(phone):
        # A landline abroad: the phone, not its country, takes no text.
        raise _no_text(_TEXT_REFUSED, reach, _NOT_MOBILE_NO_CALL)
    sender = await _code_sender(db, phone)
    if sender is None:
        raise _no_text(_NO_TEXT_SENDER, reach, _NO_COUNTRY)
    # Kept apart from the row: a commit below expires it.
    from_e164, provider_name = sender.e164, sender.provider
    by_name = sender.id is None
    if not by_name and await is_shared_sms_stopped(db, phone):
        if reach.refused:
            raise _no_text(_CODE_TEXTS_STOPPED, reach, _CODE_TEXTS_STOPPED_NO_CALL)
        raise _denied(_CODE_TEXTS_STOPPED)
    # A sender name takes no replies, nor does a US number from abroad.
    opt_out = not by_name and takes_replies(phone)

    gate = await check_sms_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _gate_denied(gate)
    if not in_us_or_canada(phone):
        # Texts abroad share one daily cost limit with trial texts. Its lock
        # comes after the workspace's and before the phone's and the one on
        # codes, as in the trial routes, and before this code's own log entry.
        await org_lock(db, org_id)
        try:
            fits = await trial_code_fits(db, phone, sender)
        except FreeCodesBusy:
            await db.rollback()
            raise codes_busy() from None
        if not fits:
            await db.rollback()
            raise _no_text(_TEXTS_PAUSED, reach, _TEXTS_PAUSED_NO_CALL)
    row, code, undo = await _issue(db, org_id, phone, "sms")
    await _reserve(db, principal, phone, kind, undo)
    # The send and its count are kept before any carrier call: this ends
    # the workspace, phone and code locks, so a slow carrier holds up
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
        if by_name and provider.sender_id_needs_messaging_service:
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
            # The carrier refused: the code never reached the phone, a call
            # may. A code the carrier names as a refusal of the sender or the
            # country is about the country; any other is about this phone.
            await drop_send()
            if sms_failure_reason(provider_name, result.error_code) is not None:
                raise _no_text(_NO_TEXT_SENDER, reach, _NO_COUNTRY)
            raise _no_text(_TEXT_REFUSED, reach, _CARRIER_REFUSED_NO_CALL)

    if unconfirmed:
        # The code may still arrive: answer with the check so the person can
        # type it, and say the send is not confirmed. Code texts are free.
        await mark_unconfirmed(db, org_id, undo)
    # Committed before the send: read the row as it is now.
    await db.refresh(row)
    response = await _detail(db, row, methods)
    await db.commit()
    return response


async def _send_code_call(
    db: AsyncSession,
    principal: Principal,
    lk: LiveKitClient | None,
    background: BackgroundTasks,
    phone: str,
    language: str,
    kind: CodeKind,
    reach: CallReach,
    methods: list[CodeMethod],
) -> PhoneCheckResponse:
    org_id = principal.organization_id
    # The call gate has no suspension check: POST /calls blocks a suspended
    # workspace elsewhere.
    if await check_channel_suspended(db, org_id, "voice"):
        raise _denied(_VOICE_SUSPENDED)
    gate = await check_call_allowed(db, org_id, phone)
    if not gate.allowed:
        raise _gate_denied(gate)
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
    pool = await claim_pool_number(db, capability="voice", exclude_ids=reach.blocked)
    if pool is None:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NO_CALL_LINE
        )
    # The lock on codes comes last, and the commit before the dial ends it.
    await _reserve(db, principal, phone, kind, undo)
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
    # Built before the commit: an error after it would drop the dial and
    # leave the call open with its line held.
    response = await _detail(db, row, methods)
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


@router.get(
    "/{check_id}",
    response_model=PhoneCheckResponse,
    responses=_NOT_FOUND_RESPONSE,
)
async def read_phone_check(
    check_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PhoneCheckResponse:
    """Read one phone check: how its last code call ended, and how a new code
    can reach the phone.

    After a code by `call`, read it every few seconds while `last_call` is
    `ringing`. On `not_answered` or `failed`, offer a new code by one of
    `methods`.
    """
    row = await db.scalar(
        select(PhoneCheck).where(
            PhoneCheck.id == check_id,
            PhoneCheck.organization_id == principal.organization_id,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=str(CheckNotFound())
        )
    # As the start refuses them: a check carried over from before codes can
    # be in a country Hail does not serve, and a phone can become a Hail number.
    if not _sold(row.phone_e164) or await is_hail_number(db, row.phone_e164):
        return await _detail(db, row, [])
    reach = await call_reach(db, row.phone_e164)
    # That can wait on the carrier: read the row as it is now.
    await db.refresh(row)
    costs = await _code_costs(db, row.phone_e164, reach)
    methods = await _methods(db, row.organization_id, row.phone_e164, costs)
    return await _detail(db, row, methods)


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
