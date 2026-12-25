"""Hail's own check calls from a pool line: the dial and the finalize.

The phone system ownership check (``hailhq.api.connected_numbers``) and the
phone check code call (``hailhq.api.routes.phone_checks``) both close their
call here. Neither sends a customer webhook. The ownership check bills the
answered time like any other call from a pool line; the code call is free.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from uuid import UUID

from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.carrier_routing import voice_route
from hailhq.core.db import session_scope
from hailhq.core.internal_webhook import notify_usage_event_recorded
from hailhq.core.livekit import LiveKitClient, SipCallError, dial_never_started
from hailhq.core.models import Call, CallEvent, PhoneNumber, UsageEvent
from hailhq.core.phone_checks import (
    PHONE_CHECK_LINE_SECONDS,
    PHONE_CHECK_RING_SECONDS,
    CodeUndo,
    undo_code,
)
from hailhq.core.pool import release_pool_reservation
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from hailhq.core.sip_outcomes import sip_outcome
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# How often the code call looks whether the voicebot hung up.
ROOM_POLL_SECONDS = 1.0
# Code call stages that end before the phone can ring.
_BEFORE_RING = frozenset({"carrier_route", "room_create", "agent_dispatch"})


async def finish_check_call(
    db: AsyncSession,
    call_id: UUID,
    organization_id: UUID,
    room_name: str | None,
    started_at: datetime | None,
    answered_at: datetime | None,
    failure: str | None,
    *,
    billed: bool,
) -> None:
    """Close a check call once (a call another writer closed stays as it
    is and is not billed), free the pool line, and bill the answered time
    when ``billed``. Also closes the phone check code call
    (``hailhq.api.routes.phone_checks``), which is free."""
    ended_at = datetime.now(timezone.utc)
    if failure is not None and answered_at is None:
        status, end_reason = "failed", failure
    elif answered_at is not None:
        status, end_reason = "completed", CallEndReason.NORMAL_HANGUP.value
    else:
        status, end_reason = "no_answer", CallEndReason.USER_UNAVAILABLE.value
    usage_event_id: str | None = None
    try:
        result = await db.execute(
            update(Call)
            .where(Call.id == call_id, Call.status.not_in(TERMINAL_CALL_STATUSES))
            .values(
                status=status,
                end_reason=end_reason,
                livekit_room=room_name,
                started_at=started_at,
                answered_at=answered_at,
                ended_at=ended_at,
            )
        )
        if (result.rowcount or 0) > 0:
            db.add(
                CallEvent(
                    call_id=call_id,
                    kind="state_change",
                    payload={"from": "ringing", "to": status, "reason": end_reason},
                )
            )
            if billed and answered_at is not None:
                usage = UsageEvent(
                    organization_id=organization_id,
                    channel="voice",
                    units=max(int((ended_at - answered_at).total_seconds() * 1000), 0),
                    ref=str(call_id),
                )
                db.add(usage)
                await db.flush()
                usage_event_id = str(usage.id)
        await release_pool_reservation(db, call_id=call_id)
        await db.commit()
    except BaseException:
        logger.warning("could not finalize check call %s", call_id, exc_info=True)
        await db.rollback()
        raise
    if usage_event_id is not None:
        notify_usage_event_recorded(usage_event_id)


async def _wait_for_hang_up(lk: LiveKitClient, room_name: str) -> bool:
    """Wait until the voicebot deletes the room after the code line, at most
    ``PHONE_CHECK_LINE_SECONDS``. True when the room is gone."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PHONE_CHECK_LINE_SECONDS
    while (left := deadline - loop.time()) > 0:
        await asyncio.sleep(min(ROOM_POLL_SECONDS, left))
        try:
            if not await lk.room_exists(room_name):
                return True
        except Exception as exc:
            logger.warning(
                "could not read phone check room %s (%s)",
                room_name,
                type(exc).__name__,
            )
    return False


async def _rollback(db: AsyncSession, call_id: UUID) -> None:
    """Roll back, logging a failure: the finalize needs a clean session."""
    try:
        await db.rollback()
    except Exception:
        logger.warning("rollback failed for phone check call %s", call_id)


async def _undo_code(
    db: AsyncSession,
    organization_id: UUID,
    call_id: UUID,
    undo: CodeUndo,
    *,
    refused: bool,
) -> None:
    """:func:`undo_code` in its own transaction. A failure is logged: the
    call must still be closed and its line freed. A cancel rolls back too,
    then goes on."""
    try:
        await undo_code(db, organization_id, undo, refused=refused)
        await db.commit()
    except Exception as exc:
        logger.warning(
            "could not put back the code for phone check call %s (%s)",
            call_id,
            type(exc).__name__,
        )
        await _rollback(db, call_id)
    except BaseException:
        await _rollback(db, call_id)
        raise


async def place_code_call(
    lk: LiveKitClient,
    call_id: UUID,
    organization_id: UUID,
    pool_id: UUID,
    phone: str,
    code: str,
    language: str,
    undo: CodeUndo,
) -> None:
    """Dial the phone from the pool line; the voicebot says the code once
    the phone answers, then hangs up. When the room is gone (at most
    ``PHONE_CHECK_LINE_SECONDS`` after the answer), close the call (free,
    never billed) and free the line. Runs after the response, in its
    own session. Never logs the code: errors by type only, since the
    dispatch request holds it.

    A failure before the phone can ring (an earlier stage, or LiveKit
    refusing the dial request) puts the previous code back and drops this
    send (``undo``): the new code never reached the phone. So does a carrier
    that refuses the call, but that send still counts toward the limits.

    A restart in the middle leaves the call open: the stale call sweeper
    closes it (no customer webhook) and the pool sweeper frees the line."""
    async with session_scope() as db:
        room_name: str | None = None
        room_gone = False
        started_at: datetime | None = None
        answered_at: datetime | None = None
        failure: str | None = None
        never_rang = refused = False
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
                sip_code = exc.sip_status_code
                logger.info(
                    "phone check call %s not answered (sip %s)", call_id, sip_code
                )
                # With no SIP answer the phone may have rung.
                if sip_code is not None and sip_outcome(sip_code) == "failed":
                    refused = True
                    failure = CallEndReason.SIP_TRUNK_FAILURE.value
            else:
                answered_at = datetime.now(timezone.utc)
                room_gone = await _wait_for_hang_up(lk, room_name)
        except Exception as exc:
            logger.warning(
                "phone check call %s failed at %s (%s)",
                call_id,
                stage,
                type(exc).__name__,
            )
            # On purpose, a dial with an unknown outcome (a timeout, not a
            # SIP answer) is closed as failed and not billed.
            if answered_at is None:
                failure = CallEndReason(f"{stage}_failed").value
            never_rang = answered_at is None and (
                stage in _BEFORE_RING or dial_never_started(exc)
            )
        finally:
            # A failed statement leaves the transaction broken; the finalize
            # needs a clean one. Only reads are open here.
            await _rollback(db, call_id)
            if room_name is not None and not room_gone:
                try:
                    await lk.delete_room(room_name)
                except Exception as exc:
                    logger.warning(
                        "could not delete phone check room %s (%s)",
                        room_name,
                        type(exc).__name__,
                    )
            try:
                if never_rang or refused:
                    await _undo_code(
                        db, organization_id, call_id, undo, refused=refused
                    )
            finally:
                # Even when the undo is cancelled: the call must be closed
                # and its line freed, on a clean session.
                await _rollback(db, call_id)
                await finish_check_call(
                    db,
                    call_id,
                    organization_id,
                    room_name,
                    started_at,
                    answered_at,
                    failure,
                    # Phone check codes are free.
                    billed=False,
                )
