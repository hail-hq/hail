"""The tools of the workspace's connected tools (``agents.integration_tools``),
bound to one conversation. Each integration's module binds its own tools
(``integration_tool_specs``); this one asks them all, so a call, text or
email reply gets every integration tool its agent turned on.
"""

from __future__ import annotations

import logging
from typing import Final
from uuid import UUID

from hailhq.core.agent_tools import calendar, highlevel, zendesk
from hailhq.core.agent_tools.spec import ToolSpec
from hailhq.core.db import session_scope
from hailhq.core.integrations.store import Where
from hailhq.core.models import Agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "SPECS",
    "Where",
    "booked_note",
    "integration_tool_specs",
    "load_agent_integration_tool_specs",
    "load_integration_tool_specs",
]

logger = logging.getLogger("hailhq.core.agent_tools")

_MODULES: Final = (zendesk, calendar, highlevel)
# Every integration tool, unbound (the registry's list).
SPECS: Final[tuple[ToolSpec, ...]] = tuple(s for m in _MODULES for s in m.SPECS)


async def booked_note(where: Where) -> str | None:
    """What an earlier, failed run of this reply booked, in any connected
    tool, for a new run that gets no tools to learn it from. Never raises."""
    found = [await m.booked_note(where) for m in (calendar, highlevel)]
    return "\n".join(note for note in found if note) or None


async def integration_tool_specs(
    session: AsyncSession, conv: Where, allowed: list[str] | None
) -> list[ToolSpec]:
    """The integration tools ``allowed`` names (an agent's
    ``integration_tools``), bound to ``conv``; only those of tools the
    workspace may use now."""
    if not allowed:
        return []
    found: list[ToolSpec] = []
    for module in _MODULES:
        found.extend(await module.integration_tool_specs(session, conv, allowed))
    return found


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
