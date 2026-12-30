"""Phone legs in a call's room: dialing and hanging up second legs (the
agent handover and the call flow rings), and ending the whole room."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID

from hailhq.core.browser_calls import browser_identity
from hailhq.core.call_limits import HANDOVER_SILENCE_SECONDS
from livekit import rtc
from livekit.api import (
    DeleteRoomRequest,
    RoomParticipantIdentity,
    ServerError,
    ServerErrorCode,
)

logger = logging.getLogger("hailhq.voicebot")

# On a leg Hail dials for a call: how long that person may be on the line, in
# seconds from their answer (their limit, and what the balance pays for them).
# LiveKit keeps it with the leg, so a process that takes the call over
# (hailhq.voicebot.resume) has the limit of the very person connected.
ALLOWED_SECONDS_ATTRIBUTE = "hail.allowed_seconds"


def allowed_attributes(limit: int, max_seconds: int | None) -> dict[str, str]:
    """The dial's participant attributes. ``max_seconds``: what the balance
    pays for, None when it sets no limit."""
    allowed = min((s for s in (limit, max_seconds) if s and s > 0), default=None)
    return {} if allowed is None else {ALLOWED_SECONDS_ATTRIBUTE: str(allowed)}


# On a handover leg with an answer check. Such a leg is moved into the call's
# room only once it passed, so there the mark says a person answered.
ANSWER_CHECKED_ATTRIBUTE = "hail.answer_checked"


def allowed_seconds(participant: Any) -> int | None:
    """What :func:`allowed_attributes` gave the leg; None when it has none."""
    value = (participant.attributes or {}).get(ALLOWED_SECONDS_ATTRIBUTE, "")
    return int(value) if value.isdecimal() and int(value) > 0 else None


async def remove_leg(ctx: Any, identity: str, call_id: UUID) -> bool:
    """Hang up a second leg. Two tries; False when both failed. A leg
    already gone counts as removed."""
    for _ in range(2):
        if identity not in ctx.room.remote_participants:
            return True
        try:
            await ctx.api.room.remove_participant(
                RoomParticipantIdentity(room=ctx.room.name, identity=identity)
            )
            return True
        except Exception as exc:
            # The type only: the leg's identity holds its phone number.
            logger.error(
                "call_id=%s could not drop the handover leg (%s)",
                call_id,
                type(exc).__name__,
            )
    return False


ROOM_DELETE_TIMEOUT_SECONDS = 2.0
# Under a deadline, room deletion stops this early so removing the phone
# legs still has time.
SIP_REMOVE_RESERVE_SECONDS = 1.0


async def drop_room(ctx: Any, call_id: UUID, deadline: float | None = None) -> bool:
    """Bound room teardown, with SIP removal as a fallback.

    Use RoomService directly: JobContext.delete_room in Agents 1.8.8
    suppresses API errors, so awaiting it does not confirm disconnection.
    A missing room/participant already satisfies the requested teardown.

    ``deadline`` (event loop time) shortens the tries so teardown ends by
    it when it can. The first delete try and the phone leg removal each
    get at least ``SIP_REMOVE_RESERVE_SECONDS``, so a teardown that
    starts late can end up to about 2 s past the deadline.
    """
    loop = asyncio.get_running_loop()

    def budget(reserve: float) -> float:
        if deadline is None:
            return ROOM_DELETE_TIMEOUT_SECONDS
        return min(ROOM_DELETE_TIMEOUT_SECONDS, deadline - loop.time() - reserve)

    for attempt in range(3):
        timeout = budget(SIP_REMOVE_RESERVE_SECONDS)
        if attempt == 0 and deadline is not None:
            # At or past the deadline: one real try still beats the budget.
            timeout = max(timeout, SIP_REMOVE_RESERVE_SECONDS)
        elif timeout <= 0:
            break
        try:
            async with asyncio.timeout(timeout):
                await ctx.api.room.delete_room(DeleteRoomRequest(room=ctx.room.name))
            return True
        except ServerError as exc:
            if exc.code == ServerErrorCode.NOT_FOUND:
                return True
        except Exception:
            pass
        logger.warning(
            "call_id=%s room deletion attempt %d failed", call_id, attempt + 1
        )

    remove_timeout = max(budget(0), SIP_REMOVE_RESERVE_SECONDS)

    async def remove_sip(identity: str) -> bool:
        try:
            async with asyncio.timeout(remove_timeout):
                await ctx.api.room.remove_participant(
                    RoomParticipantIdentity(room=ctx.room.name, identity=identity)
                )
            return True
        except ServerError as exc:
            if exc.code == ServerErrorCode.NOT_FOUND:
                return True
        except Exception:
            pass
        return False

    # Remove only the people on this job's call: its phone legs and the person
    # in the browser.
    identities = _leg_identities(ctx, call_id)
    if not identities:
        # No phone leg in view: most likely gone already, but the room API
        # never confirmed it.
        logger.warning(
            "call_id=%s room deletion unconfirmed; no phone legs in view", call_id
        )
        return False
    if all(await asyncio.gather(*(remove_sip(i) for i in identities))):
        return True
    logger.error(
        "call_id=%s could not disconnect phone legs after room teardown", call_id
    )
    return False


def _leg_identities(ctx: Any, call_id: UUID) -> list[str]:
    return [
        p.identity
        for p in ctx.room.remote_participants.values()
        if getattr(p, "kind", None) == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        or p.identity == browser_identity(call_id)
    ]


def start_room_teardown(
    ctx: Any, bridge_state: dict[str, Any], call_id: UUID
) -> asyncio.Task[bool]:
    """Publish the task before yielding or requesting job shutdown."""
    task = bridge_state.get("room_delete_task")
    if task is None:
        bridge_state["ending"] = True
        task = asyncio.create_task(
            drop_room(ctx, call_id, bridge_state.get("teardown_deadline"))
        )
        bridge_state["room_delete_task"] = task
    return task


__all__ = [
    "ALLOWED_SECONDS_ATTRIBUTE",
    "ANSWER_CHECKED_ATTRIBUTE",
    "HANDOVER_SILENCE_SECONDS",
    "ROOM_DELETE_TIMEOUT_SECONDS",
    "SIP_REMOVE_RESERVE_SECONDS",
    "allowed_attributes",
    "allowed_seconds",
    "drop_room",
    "remove_leg",
    "start_room_teardown",
]
