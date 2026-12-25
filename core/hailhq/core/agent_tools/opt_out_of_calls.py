"""opt_out_of_calls: the other person asks not to be called again.

On every call, whatever the agent's instructions or ``tools`` list say: a
do-not-call request must be honored, so it is Hail's behavior, never a line
a customer can delete. Not in ``all_tools()``, which feeds the names a
customer may allow-list; ``call_tools()`` includes it and ``on_every_call``
keeps it on.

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
import uuid
from typing import Any

from hailhq.core.agent_tools.spec import NO_CALL, Refusal, ToolContext, ToolSpec
from hailhq.core.welcome_calls import hail_pays
from sqlalchemy.ext.asyncio import AsyncSession

NAME = "opt_out_of_calls"
# ``suppressions.source`` of an opt-out the person asked for on a call.
SOURCE = "call_request"

SAVED = (
    "Saved: this business will not call them again. Tell them so in one "
    "short sentence, say goodbye, and use end_call."
)
# The route's reasons for saving nothing, as the model reads them. None
# promises that the calls stop.
_REFUSALS = {
    "own_team": Refusal(
        "Nothing saved: this phone belongs to the business's own team. Say "
        "goodbye and use end_call."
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
    reply = await ctx.api.post("/internal/agent/opt-out", {"call_id": str(ctx.call_id)})
    if reply.get("ok") is True:
        return SAVED
    return _REFUSALS.get(str(reply.get("reason")), _FAILED)


def _bind(metadata: dict[str, Any]) -> ToolSpec | None:
    """Not on Hail's own welcome call: Hail calls the workspace's own phone
    there, once, and records an opt-out in the call's summary instead."""
    return None if hail_pays(metadata) else SPEC


SPEC = ToolSpec(
    name=NAME,
    description=(
        "Save that the other person does not want calls from this business "
        "again. Use it right away when they clearly ask not to be called "
        "again, or to be taken off the call list, in any language. Not for "
        "someone who is only busy now or asks for a call back later. Never "
        "say this tool's name aloud."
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
