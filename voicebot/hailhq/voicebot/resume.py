"""Take over a live call from a voicebot process that died.

LiveKit gives the room, with the caller still in it, to another worker. What
the first one stored is read in ``hailhq.core.call_resume``; this module looks
at the room: who is in it, and what the dead process left open.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from hailhq.core.agent_tools import transfer_call, wait_for_other_party
from hailhq.core.call_legs import LegRecord, close_live_leg
from hailhq.core.call_resume import CallResume, Turn, resume_call
from hailhq.core.db import session_scope
from hailhq.core.prompts import call_resumed_outcome
from hailhq.voicebot.call_languages import text_language
from hailhq.voicebot.forward_ring import forward_state, is_forward_leg
from hailhq.voicebot.ring_room import ring_room_name
from hailhq.voicebot.spoken_lines import SPOKEN_LINES
from livekit import rtc
from livekit.agents.llm import ChatContext, FunctionCall, FunctionCallOutput
from livekit.api import DeleteRoomRequest, ListRoomsRequest

logger = logging.getLogger("hailhq.voicebot")

# How long closing the dead process's ring rooms may hold up the call.
RING_ROOM_CLOSE_SECONDS = 3.0
# How long a dead process's agent may still be listed in the room: LiveKit
# drops a participant about 15 seconds after its connection stops.
AGENT_GONE_SECONDS = 20.0
AGENT_GONE_POLL_SECONDS = 0.25

# A leg Hail dialed into the call (``agent.human_identity``,
# ``forward_ring.forward_identity``). LiveKit names the caller's leg.
_DIALED_LEG = re.compile(r"(?:human|fwd)-([0-9a-f-]{36})-\d+")


def dialed_leg_call_id(identity: str) -> UUID | None:
    """The call a handover or forward leg belongs to; None for any other
    participant, the caller's leg included."""
    match = _DIALED_LEG.fullmatch(identity)
    return UUID(match[1]) if match else None


async def other_agent_gone(room: Any) -> bool:
    """Whether no other agent is in the room. One still there after
    ``AGENT_GONE_SECONDS`` is alive and runs the call: this process must not
    touch it."""

    def here() -> bool:
        return any(
            p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
            for p in room.remote_participants.values()
        )

    try:
        async with asyncio.timeout(AGENT_GONE_SECONDS):
            while here():
                await asyncio.sleep(AGENT_GONE_POLL_SECONDS)
    except TimeoutError:
        return False
    return True


def _phone_legs(room: Any) -> list[Any]:
    return [
        p
        for p in room.remote_participants.values()
        if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
    ]


def other_party_leg(room: Any) -> Any | None:
    """The phone leg of the person the call is with: the caller, or on an
    outbound call the person Hail called. Never a leg dialed for them."""
    return next(
        (p for p in _phone_legs(room) if dialed_leg_call_id(p.identity) is None), None
    )


def connected_person(room: Any) -> Any | None:
    """The handover contact or forwarded person already in the call's room.
    A leg gets there only after it was answered."""
    return next(
        (p for p in _phone_legs(room) if dialed_leg_call_id(p.identity) is not None),
        None,
    )


async def _close_ring_rooms(ctx: Any, call_id: UUID) -> None:
    """Hang up the legs the dead process was still ringing. Each is in a room
    of its own, where its line would ring or wait on with nobody there."""
    prefixes = tuple(
        ring_room_name(ctx.room.name, f"{kind}-{call_id}-") for kind in ("human", "fwd")
    )
    try:
        async with asyncio.timeout(RING_ROOM_CLOSE_SECONDS):
            listed = await ctx.api.room.list_rooms(ListRoomsRequest())
            await asyncio.gather(
                *(
                    ctx.api.room.delete_room(DeleteRoomRequest(room=room.name))
                    for room in listed.rooms
                    if room.name.startswith(prefixes)
                )
            )
    except Exception as exc:
        logger.warning(
            "call_id=%s old ring rooms not closed (%s)", call_id, type(exc).__name__
        )


async def take_over(
    ctx: Any, call_id: UUID, state: dict[str, Any]
) -> CallResume | None:
    """Read what the call had reached and bring ``state`` (the call's bridge
    state) up to it. None when the call is not in progress: it then starts as
    any call does."""
    try:
        async with session_scope() as db:
            resume = await resume_call(db, call_id)
    except Exception:
        # The caller of this ends the call: no phone may ring on for it.
        await _close_ring_rooms(ctx, call_id)
        raise
    if resume is None:
        return None
    logger.warning(
        "call_id=%s goes on in this process after %.0fs, %d turns",
        call_id,
        resume.used_seconds,
        len(resume.turns),
    )
    await _close_ring_rooms(ctx, call_id)
    if resume.recording_begun:
        state["recording_notice_said"] = True
    # A later dial gets its own identity, never an earlier leg's: that leg may
    # still be in a ring room that could not be closed, and the leg tracker
    # keeps one record per identity.
    state["attempt"] = sum(
        t.name == transfer_call.SPEC.name and t.ok is not False for t in resume.tools
    )
    forward_state(state)["dials"] = resume.forward_dials
    person = connected_person(ctx.room)
    bridged = None
    if person is not None and is_forward_leg(person.identity, call_id):
        forward = forward_state(state)
        forward["bridged"] = bridged = person.identity
        forward["open"].add(bridged)
        # The dial-time row can be missing (it fails open).
        forward["dials"] = max(forward["dials"], int(bridged.rsplit("-", 1)[1]))
    elif person is not None:
        state["human"] = person.identity
        state["connected"] = True
        state["attempt"] = max(state["attempt"], int(person.identity.rsplit("-", 1)[1]))
    # The connected leg keeps its row until the call ends; the others ended.
    number = (person.attributes or {}).get("sip.phoneNumber") if bridged else None
    for row_id, dialed in resume.open_forward_legs.items():
        if number and dialed == number:
            state.setdefault("live_legs", {})[bridged] = row_id
            number = None
        else:
            await close_live_leg(row_id)
    return resume


def gone_legs(
    resume: CallResume, seen: list[LegRecord], *, inbound: bool
) -> list[LegRecord]:
    """The legs that hung up while no process ran the call. ``seen`` (the leg
    tracker's) lacks them, and a call is priced from its legs: one left out
    would be free. Their carrier ids died with the first process, so they are
    priced from the rate table."""
    now = datetime.now(timezone.utc)

    def leg(role, direction, seconds, number=None, row_id=None) -> LegRecord:
        start = now - timedelta(seconds=seconds)
        return LegRecord(
            role=role,
            direction=direction,
            sip_call_id=None,
            carrier_call_id=None,
            to_e164=number,
            joined_at=start,
            answered_at=start,
            left_at=now,
            row_id=row_id,
        )

    gone = []
    if not any(r.role == "call" for r in seen):
        # No number: the rater then takes the call's own.
        gone.append(
            leg("call", "inbound" if inbound else "outbound", resume.used_seconds)
        )
    if resume.person_seconds is not None and all(r.role == "call" for r in seen):
        # The row of a connected forward leg is the only one still open.
        row_id, number = next(
            iter(resume.open_forward_legs.items() if resume.person_forwarded else ()),
            (None, None),
        )
        gone.append(
            leg(
                "forward" if resume.person_forwarded else "handover",
                "outbound",
                resume.person_seconds,
                number or resume.person_number,
                row_id,
            )
        )
    return gone


def _notices() -> set[str]:
    """The recording notice in every language, as said before the greeting."""
    return {lines.recording_notice for lines in SPOKEN_LINES.values()}


def said_opening(resume: CallResume) -> bool:
    """The agent had spoken, beyond the recording notice that comes before
    the greeting: no greeting or AI notice again."""
    notices = _notices()
    return any(
        turn.role == "assistant" and turn.text not in notices for turn in resume.turns
    )


def last_language(resume: CallResume, allowed: Sequence[str]) -> str | None:
    """The language the conversation was in, among ``allowed``, told from the
    newest stored turn of either side that is long enough to tell (a person's
    short answers often are not, the agent's replies to them are)."""
    try:
        for turn in reversed(resume.turns):
            if turn.text in _notices():
                continue
            told = text_language(turn.text, allowed)
            if told is not None:
                return told
    except Exception as exc:
        logger.warning("call language not told (%s)", type(exc).__name__)
    return None


def was_on_hold(resume: CallResume) -> bool:
    """The other party had asked the agent to wait, and has not come back
    since: a queue announcement keeps the hold."""
    held = max(
        (t.at for t in resume.tools if t.name == wait_for_other_party.NAME and t.ok),
        default=None,
    )
    return held is not None and (
        resume.last_words_at is None or resume.last_words_at <= held
    )


def stored_chat(resume: CallResume) -> ChatContext:
    """The conversation so far, for the agent that goes on with it: the turns
    and, as tool calls with their results, what the agent already did."""
    chat = ChatContext.empty()
    for item in sorted([*resume.turns, *resume.tools], key=lambda i: i.at):
        if isinstance(item, Turn):
            chat.add_message(role=item.role, content=item.text, created_at=item.at)
            continue
        call = FunctionCall(
            call_id=f"resumed_{len(chat.items)}",
            name=item.name,
            arguments=item.args,
            created_at=item.at,
        )
        result = FunctionCallOutput(
            call_id=call.call_id,
            name=item.name,
            output=call_resumed_outcome(item.name, item.ok),
            is_error=item.ok is False,
            created_at=item.at,
        )
        chat.insert([call, result])
    return chat


__all__ = [
    "connected_person",
    "dialed_leg_call_id",
    "gone_legs",
    "last_language",
    "other_agent_gone",
    "other_party_leg",
    "said_opening",
    "stored_chat",
    "take_over",
    "was_on_hold",
]
