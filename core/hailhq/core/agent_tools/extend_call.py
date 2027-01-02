"""extend_call: add minutes to the call before its time limit ends.

session_control tier: it changes only its own call, but the added minutes
are billed like the rest of the call, so the API decides how much is added
(``POST /internal/agent/extend-call``): never more than the workspace
balance and plan pay for, and never more than
``EXTEND_MAX_TOTAL_SECONDS`` per call. The voicebot then moves the call's
deadline (``ToolContext.time_limit``).

The request names the new limit, not the minutes to add, so a resent
request (``AgentApiClient.post`` retries a timeout) never adds twice.
"""

from __future__ import annotations

import uuid
from typing import Any

from hailhq.core.agent_tools.spec import NO_CALL, Refusal, ToolContext, ToolSpec
from hailhq.core.call_limits import (
    EXTEND_MAX_TOTAL_SECONDS,
    EXTEND_STEP_MAX_MINUTES,
    duration_words,
)
from sqlalchemy.ext.asyncio import AsyncSession

NAME = "extend_call"

# Every answer that adds no time is a Refusal (the tool_call event says
# ok false).
_UNAVAILABLE = Refusal("I can't add time to this call right now.")
_ENDING = Refusal("The call is already ending.")
_FINISH = " Finish the task in the time left and confirm the details you still need."
# Why the API refused, as the model reads it. Never billing words the
# agent could repeat to the other party.
_AFTER_TRANSFER = Refusal("Time can't be added to this call after a transfer.")
_REFUSALS = {
    "max_total": Refusal("This call already has all the extra time it can get."),
    "balance": Refusal("More time can't be added to this call."),
    # The API's reason once a handover dial was approved.
    "handover": _AFTER_TRANSFER,
    # The voicebot's: a contact on the line, or a transfer tried.
    "transferred": _AFTER_TRANSFER,
}
_REFUSED = Refusal("Time could not be added right now.")


def _minutes(raw: Any) -> int | None:
    """``raw`` as whole minutes in 1..EXTEND_STEP_MAX_MINUTES, else None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if not isinstance(raw, int) or not 1 <= raw <= EXTEND_STEP_MAX_MINUTES:
        return None
    return raw


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


async def _execute(ctx: ToolContext, args: dict[str, Any]) -> str:
    if ctx.call_id is None:
        return NO_CALL
    limit = ctx.time_limit
    if limit is None or ctx.api is None:
        return _UNAVAILABLE
    blocked = limit.blocked()
    if blocked == "ending":
        return _ENDING
    if blocked is not None:
        return _REFUSALS.get(blocked, _REFUSED)
    minutes = _minutes(args.get("minutes"))
    if minutes is None:
        return Refusal(
            f"Ask for a whole number of minutes from 1 to {EXTEND_STEP_MAX_MINUTES}."
        )
    before = limit.limit_seconds
    reply = await ctx.api.post(
        "/internal/agent/extend-call",
        {"call_id": str(ctx.call_id), "limit_seconds": before + minutes * 60},
    )
    now = reply.get("max_duration_seconds")
    if isinstance(now, int):
        # Only grows: a reply to a resent request cannot shorten it.
        limit.set_limit(now)
    added = limit.limit_seconds - before
    if limit.blocked() == "ending":
        # The goodbye started while the request ran. Minutes the API added
        # still count (they are billed), so that run is not a refusal.
        return _ENDING if added <= 0 else str(_ENDING)
    left = duration_words(limit.seconds_left())
    # A resent request whose first try added less than asked comes back
    # refused, but the limit grew: that is the answer that counts.
    if added <= 0 and not reply.get("ok"):
        refusal = _REFUSALS.get(str(reply.get("reason")), _REFUSED)
        return Refusal(f"{refusal} The call ends in about {left}.{_FINISH}")
    if added <= 0:
        return Refusal(f"The call ends in about {left}.")
    out = f"Added {duration_words(added)}. The call now ends in about {left}."
    if not reply.get("extend_left_seconds"):
        out += " No more time can be added after this."
    return out


SPEC = ToolSpec(
    name=NAME,
    description=(
        "Add minutes to this call before its time limit ends. Use it when "
        "the task needs more time than is left, for example when the other "
        "person is still working on your request. Ask them how much time "
        "they need when it is not clear, or decide yourself. Each use adds "
        f"1 to {EXTEND_STEP_MAX_MINUTES} minutes, and a call can get at most "
        f"{EXTEND_MAX_TOTAL_SECONDS // 60} extra minutes in total. It returns "
        "when the call now ends, or why no time was added."
    ),
    parameters={
        "type": "object",
        "properties": {
            "minutes": {
                "type": "integer",
                "minimum": 1,
                "maximum": EXTEND_STEP_MAX_MINUTES,
                "description": "Minutes to add.",
            }
        },
        "required": ["minutes"],
    },
    risk_tier="session_control",
    is_available=_always,
    execute=_execute,
    # Runs at once: there is no goodbye to wait for.
    waits_for_speech=False,
    # "Okay" over the agent's sentence must not cancel the added time.
    uninterruptible=True,
    held_only_while_running=True,
    # On every call, whatever its `tools` list says: a
    # call should be able to finish its task. A call without a time limit
    # or without the API (which holds the added minutes) does not get it.
    on_every_call=True,
    needs=frozenset({"api", "time_limit"}),
)

__all__ = ["NAME", "SPEC"]
