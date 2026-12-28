"""The tools of the workspace's connected tools (``agents.integration_tools``),
bound to one conversation. Each integration's module binds its own tools
(``integration_tool_specs``); this one asks them all, so a call, text or
email reply gets every integration tool its agent turned on.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any, Final
from uuid import UUID

from hailhq.core.agent_tools import calendar, highlevel, zendesk
from hailhq.core.agent_tools.spec import Refusal, ToolContext, ToolSpec
from hailhq.core.db import session_scope
from hailhq.core.integrations.calendar import PROVIDERS as CALENDARS
from hailhq.core.integrations.store import Where, message_bookings
from hailhq.core.models import Agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "SPECS",
    "Where",
    "booked_note",
    "earlier_booked_note",
    "integration_tool_specs",
    "load_agent_integration_tool_specs",
    "load_integration_tool_specs",
]

logger = logging.getLogger("hailhq.core.agent_tools")

_MODULES: Final = (zendesk, calendar, highlevel)
# The modules that book, with the providers each one books in.
_BOOKING: Final = {
    calendar: CALENDARS,
    highlevel: (highlevel.PROVIDER,),
}
# Every integration tool, unbound (the registry's list).
SPECS: Final[tuple[ToolSpec, ...]] = tuple(s for m in _MODULES for s in m.SPECS)


async def booked_note(where: Where) -> str | None:
    """What an earlier, failed run of this reply booked, in any connected
    tool, for a new run that gets no tools to learn it from. Never raises."""
    found = [await m.booked_note(where) for m in _BOOKING]
    return "\n".join(note for note in found if note) or None


async def earlier_booked_note(earlier: list[Where]) -> str | None:
    """What the agent booked for the messages before this one, in any connected
    tool. A reply sees those messages, never their tool results: with no word
    of it, the model finds its own booking as a taken time and takes it back.
    Never raises."""
    found = await asyncio.gather(
        *(m.booked_note(where, earlier=True) for where in earlier for m in _BOOKING)
    )
    return "\n".join(dict.fromkeys(note for note in found if note)) or None


async def integration_tool_specs(
    session: AsyncSession, conv: Where, allowed: list[str] | None
) -> list[ToolSpec]:
    """The integration tools ``allowed`` names (an agent's
    ``integration_tools``), bound to ``conv``; only those of tools the
    workspace may use now."""
    if not allowed:
        return []
    # Read before any tool runs: a note here is an earlier, failed run's.
    noted = [
        module
        for module, providers in _BOOKING.items()
        for provider in providers
        if await message_bookings(session, conv, provider)
    ]
    found: list[ToolSpec] = []
    for module in _MODULES:
        specs = await module.integration_tool_specs(session, conv, allowed)
        others = [m for m in dict.fromkeys(noted) if m is not module]
        if module in _BOOKING and others:
            specs = [_knows_others(s, conv, others) for s in specs]
        found.extend(specs)
    return found


def _knows_others(spec: ToolSpec, conv: Where, others: list[Any]) -> ToolSpec:
    """A booking tool of a reply that runs again, told what the earlier run
    booked with another connected tool: it never books a second time. Each
    module checks its own bookings itself."""
    books = spec.name.endswith("_book")
    if not books and not spec.name.endswith("_find_times"):
        return spec

    async def execute(ctx: ToolContext, args: dict[str, Any]) -> str:
        notes = [await m.booked_note(conv) for m in others]
        already = "\n".join(n for n in notes if n)
        if already and books:
            return Refusal(already)
        out = await spec.execute(ctx, args)
        return f"{already}\n{out}" if already else out

    return dataclasses.replace(spec, execute=execute)


async def load_integration_tool_specs(
    conv: Where, allowed: list[str] | None
) -> list[ToolSpec]:
    """``integration_tool_specs`` on its own short session. Never raises: a
    failure loses only these tools."""
    if allowed is None or not any(s.name in allowed for s in SPECS):
        return []
    try:
        async with session_scope() as session:
            return await integration_tool_specs(session, conv, allowed)
    except Exception:
        logger.exception(
            "%s %s: integration tools failed to load", conv.channel, conv.id
        )
        return []


async def load_agent_integration_tool_specs(
    conv: Where, agent_id: UUID
) -> list[ToolSpec]:
    """The saved agent's integration tools (``agents.integration_tools``,
    read from the database, never from call metadata), bound to ``conv``.
    Never raises: a failure loses only these tools."""
    try:
        async with session_scope() as session:
            names = (
                await session.execute(
                    select(Agent.integration_tools).where(
                        Agent.id == agent_id,
                        Agent.organization_id == conv.organization_id,
                    )
                )
            ).scalar_one_or_none()
            if not names:
                return []
            return await integration_tool_specs(session, conv, list(names))
    except Exception:
        logger.exception(
            "%s %s: integration tools failed to load", conv.channel, conv.id
        )
        return []
