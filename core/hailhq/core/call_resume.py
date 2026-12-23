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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from hailhq.core.call_allowance import HOLD_GRACE_SECONDS, SAFETY_SECONDS
from hailhq.core.call_analysis import call_transcript
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.handover import (
    FORWARD_EVENT_KIND,
    HANDOVER_ANSWERED,
    HANDOVER_EVENT_KIND,
)
from hailhq.core.models import Call, CallBalanceHold, CallEvent, CallLeg
from hailhq.core.recordings import recording_state
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

# The latest tool calls told to the model.
MAX_TOOL_LINES = 50


@dataclass(frozen=True)
class CallResume:
    """What a new process needs to go on with a call in progress."""

    # ("assistant" | "user", words), in the order they were said.
    turns: list[tuple[str, str]]
    # One line per tool call already made, with how it went.
    tools: list[str]
    limit_seconds: int
    used_seconds: float
    # A recording had started, so the recording notice was already said.
    recording_begun: bool
    # Seconds since a handover contact or a forwarded person answered.
    person_seconds: float | None = None
    # Seconds the money set aside for the call still pays for.
    paid_seconds: float | None = None
    # Forward leg rows still open, with the number each one dialed.
    open_forward_legs: dict[UUID, str] = field(default_factory=dict)

    @property
    def opened(self) -> bool:
        """The agent has spoken: no greeting again."""
        return any(role == "assistant" for role, _ in self.turns)

    @property
    def seconds_left(self) -> int:
        return max(1, int(self.limit_seconds - self.used_seconds))

    def person_seconds_left(self, limit: int) -> int:
        """The time left with a person on the line, whose own ``limit``
        counts from their answer. With no answer stored, the stale call
        sweeper still closes the row at the call's own limit, so the call
        keeps to that one too."""
        left = (
            limit - self.person_seconds
            if self.person_seconds is not None
            else min(limit, self.seconds_left)
        )
        if self.paid_seconds is not None:
            left = min(left, self.paid_seconds)
        return max(1, int(left))


def _tool_lines(payload: dict) -> list[str]:
    lines = []
    for call in payload.get("calls") or []:
        ok = call.get("ok")
        how = "result unknown" if ok is None else "done" if ok else "refused"
        args = json.dumps(call.get("args") or {}, ensure_ascii=False)
        lines.append(f"{call.get('name')} {args}: {how}")
    return lines


async def resume_call(db: AsyncSession, call_id: UUID) -> CallResume | None:
    """What was stored for a phone call in progress, or None when there is
    nothing to go on with (not answered yet, or over). Hands a recording the
    dead process had started to the new one. Commits."""
    call = await db.get(Call, call_id, with_for_update=True)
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
        (t["role"], t["text"]) for t in await call_transcript(db, call_id, texts=True)
    ]
    payloads = (
        await db.scalars(
            select(CallEvent.payload)
            .where(CallEvent.call_id == call_id, CallEvent.kind == "tool_call")
            .order_by(CallEvent.occurred_at, CallEvent.id)
        )
    ).all()
    person_at = await db.scalar(
        select(func.max(CallEvent.occurred_at)).where(
            CallEvent.call_id == call_id,
            CallEvent.kind.in_((HANDOVER_EVENT_KIND, FORWARD_EVENT_KIND)),
            CallEvent.payload["outcome"].astext == HANDOVER_ANSWERED,
        )
    )
    hold_until = await db.scalar(
        select(CallBalanceHold.hold_until).where(CallBalanceHold.call_id == call_id)
    )
    legs = (
        await db.execute(
            select(CallLeg.id, CallLeg.to_e164).where(
                CallLeg.call_id == call_id,
                CallLeg.role == "forward",
                CallLeg.left_at.is_(None),
            )
        )
    ).all()
    await db.commit()
    return CallResume(
        turns=turns,
        tools=[line for p in payloads for line in _tool_lines(p or {})][
            -MAX_TOOL_LINES:
        ],
        limit_seconds=limit,
        used_seconds=max(0.0, (now - since).total_seconds()),
        recording_begun=status not in (None, "disabled", "requested"),
        person_seconds=(now - person_at).total_seconds() if person_at else None,
        paid_seconds=(
            (hold_until - now).total_seconds() - SAFETY_SECONDS - HOLD_GRACE_SECONDS
            if hold_until
            else None
        ),
        open_forward_legs={leg_id: number or "" for leg_id, number in legs},
    )


__all__ = ["MAX_TOOL_LINES", "CallResume", "resume_call"]
