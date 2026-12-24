"""Connecting an agent to a number turns that channel on for the agent.

Used by every route that puts an agent on a number (``PATCH /numbers/{id}``,
``PUT /numbers/{id}/call-flow``), so the console, API, MCP, CLI and SDK all
behave the same. Turning a channel off stays a plain agent update.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal
from hailhq.core.models import Agent
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

ChannelField = Literal["voice_enabled", "sms_enabled"]
# The agents a call changed, with the fields it turned on.
TurnedOn = dict[UUID, list[str]]


async def turn_on_channels(
    db: AsyncSession, org_id: UUID, wanted: dict[ChannelField, Iterable[UUID]]
) -> TurnedOn:
    """Turn each channel on for its agents that have it off.

    Does not commit: call it right before the commit that connects the
    number, so a failed connection leaves the agent as it was. A paused agent
    stays paused. Pass the result to :func:`audit_turned_on` after the commit.
    """
    changed: TurnedOn = {}
    for field, agent_ids in wanted.items():
        ids = set(agent_ids)
        if not ids:
            continue
        column = getattr(Agent, field)
        rows = await db.execute(
            update(Agent)
            .where(
                Agent.id.in_(ids),
                Agent.organization_id == org_id,
                column.is_(False),
            )
            .values({field: True, "updated_at": datetime.now(timezone.utc)})
            .returning(Agent.id)
        )
        for agent_id in rows.scalars():
            changed.setdefault(agent_id, []).append(field)
    return changed


async def audit_turned_on(principal: Principal, changed: TurnedOn) -> None:
    """One ``agent.update`` row per agent, as a plain agent update writes."""
    actor_user_id, actor_kind = actor_of(principal)
    for agent_id, fields in changed.items():
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="agent.update",
            resource_type="agent",
            resource_id=agent_id,
            payload={"fields": sorted(fields)},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
