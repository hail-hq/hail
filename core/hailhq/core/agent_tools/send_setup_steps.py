"""send_setup_steps: send the person setting up this agent what is left to do.

Only on a conversation from the browser of a workspace that never paid
(``hailhq.core.setup_steps``): its dispatch names the ways the steps can go.
Hail writes the steps, so the tool takes none. Not in ``all_tools()``: no
``tools`` list names it.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Iterable
from typing import Any

from hailhq.core.agent_tools.spec import (
    NO_CALL,
    Refusal,
    ToolContext,
    ToolSpec,
    api_answer,
)
from hailhq.core.schemas import is_free_talk
from hailhq.core.setup_steps import SETUP_WAYS_META, WAYS
from sqlalchemy.ext.asyncio import AsyncSession

NAME = "send_setup_steps"
PATH = "/internal/agent/setup-steps"
# The person wants no steps: none are sent after the conversation either.
DECLINED = "none"

_DESCRIPTION = (
    "Send the person their next setup steps with Hail. Hail writes the steps "
    "from what is left to do, so you give none. Use it once they said how "
    'they want them. "none": they do not want them, and nothing is sent. Say '
    "where they went, as this returns. Never say this tool's name aloud."
)


def setup_ways(metadata: dict[str, Any]) -> list[str]:
    """The ways this conversation can send the steps, from its dispatch."""
    ways = metadata.get(SETUP_WAYS_META)
    if not is_free_talk(metadata.get("transport") or "", metadata):
        return []
    return [w for w in WAYS if w in ways] if isinstance(ways, list) else []


def _parameters(ways: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"by": {"type": "string", "enum": [*ways, DECLINED]}},
        "required": ["by"],
    }


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


async def _execute(ctx: ToolContext, args: dict[str, Any]) -> str:
    if ctx.call_id is None or ctx.api is None:
        return NO_CALL
    way = args.get("by")
    if way == DECLINED:
        return "Nothing is sent. Go on with the conversation."
    if way not in WAYS:
        return Refusal("Nothing was sent. Ask how they want the steps first.")
    return api_answer(
        await ctx.api.post(
            PATH,
            {
                "call_id": str(ctx.call_id),
                "tool_invocation_id": str(uuid.uuid4()),
                "way": way,
            },
        )
    )


def declined(items: Iterable[Any]) -> bool:
    """Whether the person wanted no steps, from the conversation's items."""
    for item in items:
        if getattr(item, "type", None) != "function_call" or item.name != NAME:
            continue
        try:
            if json.loads(item.arguments or "{}").get("by") == DECLINED:
                return True
        except (ValueError, AttributeError):
            continue
    return False


SPEC = ToolSpec(
    name=NAME,
    description=_DESCRIPTION,
    parameters=_parameters(list(WAYS)),
    risk_tier="outbound_send",
    is_available=_always,
    execute=_execute,
    on_every_call=True,
    needs=frozenset({"api"}),
)


def _bind(metadata: dict[str, Any]) -> ToolSpec | None:
    ways = setup_ways(metadata)
    if not ways:
        return None
    return dataclasses.replace(SPEC, parameters=_parameters(ways), bind=None)


SPEC = dataclasses.replace(SPEC, bind=_bind)
