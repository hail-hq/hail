"""Go on with a live phone call whose voicebot process died.

LiveKit keeps the room, with the caller in it, and gives it to another
worker. That worker reads here what the first one had stored:

* the turns said so far and the tools already run, so the agent goes on from
  there and sends or books nothing twice;
* the time used, so the call keeps its time limit;
* what the recorder of the dead process left. Its audio died with it, so the
  rest of the call is recorded from here and marked partial. A LiveKit
  Egress recording runs outside the process and goes on by itself;
* since when a person (handover or forward) is on the line, and the open
  forward leg rows.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from hailhq.core.call_analysis import call_transcript, spoken_at
from hailhq.core.call_limits import EXTEND_BASE_META, default_call_limit_seconds
from hailhq.core.handover import (
    FORWARD_EVENT_KIND,
    HANDOVER_ANSWERED,
    HANDOVER_EVENT_KIND,
    resolve_people,
)
from hailhq.core.models import Call, CallEvent, CallLeg
from hailhq.core.recordings import recording_state
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# On a ``user_turn`` row: it did not end the hold it was heard in (a queue
# announcement), so the other party is still away.
KEPT_HOLD = "kept_hold"

# The latest tool calls told to the model.
MAX_TOOL_RUNS = 50


@dataclass(frozen=True)
class Turn:
    """Words said on the call."""

    role: str  # "assistant" | "user"
    text: str
    at: float  # epoch seconds, when it started


@dataclass(frozen=True)
class ToolRun:
    """A tool call already made. ``args`` (JSON) can hold words the other
    person said: data for the chat history, never for the instructions."""

    name: str
    args: str
    ok: bool | None  # None: the result is unknown
    at: float


@dataclass(frozen=True)
class CallResume:
    """What a new process needs to go on with a call in progress."""

    # In the order they were said and made.
    turns: list[Turn]
    tools: list[ToolRun]
    limit_seconds: int
    used_seconds: float  # when this was read, see used_now
    # A recording had started, so the recording notice was already said.
    recording_begun: bool
    # When the other party last said something (epoch seconds), words that kept
    # a hold (KEPT_HOLD) left out.
    last_words_at: float | None = None
    # Seconds since a handover contact or a forwarded person answered.
    person_seconds: float | None = None
    # Whether that person came by a forward ring, and their number when known.
    person_forwarded: bool = False
    person_number: str | None = None
    # Forward leg rows still open, with the number each one dialed.
    open_forward_legs: dict[UUID, str] = field(default_factory=dict)
    # Forward legs dialed so far, open or not.
    forward_dials: int = 0
    # The limit before extend_call added time; None when it added none.
    base_limit_seconds: int | None = None
    read_at: float = field(default_factory=time.monotonic)

    @property
    def _since_read(self) -> float:
        return time.monotonic() - self.read_at

    @property
    def used_now(self) -> float:
        """The time used by now: a takeover can listen to a silent contact for
        some seconds before the agent goes on."""
        return self.used_seconds + self._since_read

    @property
    def seconds_left(self) -> int:
        return max(1, round(self.limit_seconds - self.used_now))

    def person_seconds_left(self, allowed: int | None) -> int:
        """The time left with a person on the line. ``allowed`` is what their
        leg was given, counted from their answer. Unknown: the call's own
        limit. With no answer stored, that limit counts too: the stale call
        sweeper then closes the row at it."""
        if allowed is None:
            return self.seconds_left
        if self.person_seconds is None:
            return min(allowed, self.seconds_left)
        return max(1, round(allowed - self.person_seconds - self._since_read))


def _tool_runs(payload: dict, written_at: datetime) -> list[ToolRun]:
    runs = []
    for call in payload.get("calls") or []:
        # Hail's own tools carry their start (epoch seconds).
        started = call.get("started_at")
        ok = call.get("ok")
        runs.append(
            ToolRun(
                name=str(call.get("name")),
                args=json.dumps(call.get("args") or {}, ensure_ascii=False),
                ok=ok if isinstance(ok, bool) else None,
                at=(
                    started
                    if type(started) in (int, float) and started > 0
                    else written_at.timestamp()
                ),
            )
        )
    return runs


async def resume_call(db: AsyncSession, call_id: UUID) -> CallResume | None:
    """What was stored for a phone call in progress, or None when there is
    nothing to go on with (not answered yet, or over). Hands a recording the
    dead process had started to the new one. Commits."""
    # Every outbound job asks this before its first dial: no lock until the
    # call is known to be in progress.
    status = await db.scalar(select(Call.status).where(Call.id == call_id))
    if status != "in_progress":
        await db.commit()
        return None
    call = await db.get(Call, call_id, with_for_update=True, populate_existing=True)
    if call is None or call.transport != "phone" or call.status != "in_progress":
        await db.commit()  # nothing written; ends the lock
        return None
    meta = call.metadata_ or {}
    status = meta.get("recording_status")
    if status == "recording" and not meta.get("recording_egress_id"):
        await recording_state(
            db, call_id, recording_status="requested", recording_partial=True
        )
    now = datetime.now(timezone.utc)
    since = call.answered_at or call.started_at or call.requested_at
    limit = call.max_duration_seconds or default_call_limit_seconds()
    turns = [
        Turn(t["role"], t["text"], datetime.fromisoformat(t["at"]).timestamp())
        for t in await call_transcript(db, call_id, texts=True)
    ]
    words = await db.scalars(
        select(CallEvent).where(
            CallEvent.call_id == call_id,
            CallEvent.kind == "user_turn",
            CallEvent.payload[KEPT_HOLD].astext.is_(None),
        )
    )
    last_words_at = max((spoken_at(ev).timestamp() for ev in words), default=None)
    payloads = (
        await db.execute(
            select(CallEvent.payload, CallEvent.occurred_at)
            .where(CallEvent.call_id == call_id, CallEvent.kind == "tool_call")
            .order_by(CallEvent.occurred_at, CallEvent.id)
        )
    ).all()
    person = await db.scalar(
        select(CallEvent)
        .where(
            CallEvent.call_id == call_id,
            CallEvent.kind.in_((HANDOVER_EVENT_KIND, FORWARD_EVENT_KIND)),
            CallEvent.payload["outcome"].astext == HANDOVER_ANSWERED,
        )
        .order_by(CallEvent.occurred_at.desc())
        .limit(1)
    )
    contact_id = (person.payload or {}).get("contact_id") if person else None
    contact = (
        (await resolve_people(db, call.organization_id, [contact_id])).get(contact_id)
        if contact_id
        else None
    )
    legs = (
        await db.execute(
            select(CallLeg.id, CallLeg.to_e164, CallLeg.left_at).where(
                CallLeg.call_id == call_id, CallLeg.role == "forward"
            )
        )
    ).all()
    await db.commit()
    return CallResume(
        turns=turns,
        tools=[run for p, at in payloads for run in _tool_runs(p or {}, at)][
            -MAX_TOOL_RUNS:
        ],
        limit_seconds=limit,
        used_seconds=max(0.0, (now - since).total_seconds()),
        # Requested and already partial: an earlier takeover handed it on, and
        # that process died too before it recorded.
        recording_begun=status not in (None, "disabled", "requested")
        or (status == "requested" and meta.get("recording_partial") is True),
        last_words_at=last_words_at,
        person_seconds=(now - person.occurred_at).total_seconds() if person else None,
        person_forwarded=person is not None and person.kind == FORWARD_EVENT_KIND,
        person_number=contact.phone_e164 if contact else None,
        open_forward_legs={
            leg_id: number or "" for leg_id, number, left_at in legs if left_at is None
        },
        forward_dials=len(legs),
        base_limit_seconds=meta.get(EXTEND_BASE_META),
    )


async def open_call_in_room(db: AsyncSession, room_name: str) -> UUID | None:
    """The inbound call still open in this LiveKit room (one room per inbound
    call), for a worker that finds nobody there to look it up by."""
    return await db.scalar(
        select(Call.id).where(
            Call.livekit_room == room_name,
            Call.transport == "phone",
            Call.direction == "inbound",
            Call.status.not_in(TERMINAL_CALL_STATUSES),
        )
    )


__all__ = [
    "KEPT_HOLD",
    "MAX_TOOL_RUNS",
    "CallResume",
    "ToolRun",
    "Turn",
    "open_call_in_room",
    "resume_call",
]
