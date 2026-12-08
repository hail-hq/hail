"""Second phone legs a call dials into its room: the agent handover and the
call flow rings share these."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from livekit.api import RoomParticipantIdentity

logger = logging.getLogger("hailhq.voicebot")

# How long nobody on the contact's side may stay silent after pickup before
# the agent takes the caller back. A person speaks well within it (the
# slowest seen spoke 7 s in); some mailboxes answer and never make a sound.
HANDOVER_SILENCE_SECONDS = 15.0

# SIP final responses that mean the person is there but declined / busy, and
# the ones that mean nobody picked up. Anything else is a failed dial.
SIP_BUSY = frozenset({486, 600, 603})
SIP_NO_ANSWER = frozenset({408, 480, 487})


def sip_outcome(code: int | None) -> str:
    if code in SIP_BUSY:
        return "busy"
    if code in SIP_NO_ANSWER:
        return "no_answer"
    return "failed"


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
        except Exception:
            logger.exception("call_id=%s could not drop the handover leg", call_id)
    return False


__all__ = [
    "HANDOVER_SILENCE_SECONDS",
    "SIP_BUSY",
    "SIP_NO_ANSWER",
    "remove_leg",
    "sip_outcome",
]
