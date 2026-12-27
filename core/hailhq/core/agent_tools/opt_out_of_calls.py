"""opt_out_of_calls: the other person asks not to be called again.

On every call Hail places, whatever the agent's instructions or ``tools``
list say: a do-not-call request must be honored, so it is Hail's behavior,
never a line a customer can delete. Not in ``all_tools()``, which feeds the names a
customer may allow-list; ``call_tools()`` includes it and ``on_every_call``
keeps it on.

Not on calls Hail answers: their caller ID can be faked, and a faked
number would stop the workspace from ever calling the real person. Hail
does not record the carrier's caller ID check (STIR/SHAKEN) on a call yet;
once it does, a fully checked caller can get the tool too. Until then the
prompt line falls back to passing the request on (prompts.TOOL_LINES).

The API writes the suppression row (``POST /internal/agent/opt-out``,
``hailhq.api.routes.internal.call_opt_out``): channel ``voice``, source
``call_request``, for the phone the server reads from the call, never one
the model passes. The call compliance gate then refuses the next call to
that phone from this workspace (``compliance_gate.check_call_allowed``).

It runs at once and the caller talking over the agent cannot cancel it:
people who say this often keep talking or hang up. The model then confirms
in the call's language and ends the call with end_call.
"""

from __future__ import annotations

import dataclasses
import logging
import uuid
from typing import Any

from hailhq.core.agent_tools.spec import NO_CALL, Refusal, ToolContext, ToolSpec
from hailhq.core.welcome_calls import hail_pays, sample_step
from sqlalchemy.ext.asyncio import AsyncSession

NAME = "opt_out_of_calls"
# ``suppressions.source`` of an opt-out the person asked for on a call.
SOURCE = "call_request"

logger = logging.getLogger("hailhq.core.agent_tools")

SAVED = (
    "Saved: their number gets no more calls from here. Tell them so in one "
    "short sentence, say goodbye, and use end_call."
)
# The route's reasons for saving nothing, as the model reads them. None
# promises that the calls stop.
_REFUSALS = {
    "own_team": Refusal(
        "Nothing saved: this phone belongs to the account's own team. Say "
        "goodbye and use end_call."
    ),
    "inbound": Refusal(
        "Nothing saved: requests on calls you answer go to the team. Say you "
        "will pass it on, then say goodbye and use end_call."
    ),
    "no_phone": Refusal(
        "Nothing saved: this call has no phone number to save. Say you will "
        "pass the request on, then say goodbye and use end_call."
    ),
}
_FAILED = Refusal(
    "The request could not be saved right now. Say you will pass it on, then "
    "say goodbye and use end_call."
)


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


async def _execute(ctx: ToolContext, _args: dict[str, Any]) -> str:
    if ctx.call_id is None:
        return NO_CALL
    if ctx.api is None:
        return _FAILED
    try:
        reply = await ctx.api.post(
            "/internal/agent/opt-out", {"call_id": str(ctx.call_id)}
        )
    except Exception:
        # An API error or timeout: the agent passes the request on instead.
        logger.exception("call %s: opt-out save failed", ctx.call_id)
        return _FAILED
    if reply.get("ok") is True:
        return SAVED
    return _REFUSALS.get(str(reply.get("reason")), _FAILED)


def _bind(metadata: dict[str, Any]) -> ToolSpec | None:
    """Only on calls Hail places (see the module docstring for calls it
    answers), and not on Hail's own welcome call: Hail calls the
    workspace's own phone there, once, and records an opt-out itself
    (``welcome_calls``)."""
    if metadata.get("direction") == "inbound":
        return None
    # A sample's steps ring the person's phone again: a request on one of
    # them must stop the rest (the route marks the run).
    if hail_pays(metadata) and sample_step(metadata) is None:
        return None
    return SPEC


SPEC = ToolSpec(
    name=NAME,
    description=(
        "Save that the other person does not want to be called again. Use it right away when they clearly ask not to be called "
        "again, or to be taken off the call list, in any language. Never for "
        "someone who only says they are not interested, is busy now, or asks "
        "for a call another time. Never say this tool's name aloud."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
    risk_tier="session_control",
    is_available=_always,
    execute=_execute,
    waits_for_speech=False,
    uninterruptible=True,
    on_every_call=True,
    needs=frozenset({"api"}),
)
SPEC = dataclasses.replace(SPEC, bind=_bind)


__all__ = ["NAME", "SAVED", "SOURCE", "SPEC"]
