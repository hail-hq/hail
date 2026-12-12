"""Forward ring outcomes: one call event per target, and ``call.forwarded``
when a target is connected.

A forward ring dials every target of a call flow ``ring`` step at once
(spec: docs/superpowers/specs/2026-12-01-call-routing-design.md). The event
kind is ``forward``; an answered one counts like an answered handover
(:data:`hailhq.core.handover.ANSWERED_HANDOVER_SQL`).
"""

from __future__ import annotations

from uuid import UUID

from hailhq.core.handover import (
    FORWARD_EVENT_KIND,
    HANDOVER_ANSWERED,
    has_answered_handover,
    resolve_people,
)
from hailhq.core.models import Call, CallEvent
from hailhq.core.webhook_events import WebhookEventType
from hailhq.core.webhook_fanout import call_event_data, fanout_call_event
from sqlalchemy.ext.asyncio import AsyncSession


async def record_forward(
    db: AsyncSession,
    call_id: UUID,
    *,
    node_key: str,
    contact_id: str,
    outcome: str,
    sip_status: int | None,
    ring_ms: int,
) -> None:
    """One ``forward`` call event for a target's outcome. On ``answered``
    also send ``call.forwarded``, once per call: a retried answer records
    nothing more. Commits."""
    call = await db.get(Call, call_id)
    if call is None:
        return
    if outcome == HANDOVER_ANSWERED and await has_answered_handover(db, call.id):
        return
    person = (await resolve_people(db, call.organization_id, [contact_id])).get(
        contact_id
    )
    db.add(
        CallEvent(
            call_id=call.id,
            kind=FORWARD_EVENT_KIND,
            payload={
                "node_key": node_key,
                "contact_id": contact_id,
                "name": person.name if person else None,
                "outcome": outcome,
                "sip_status": sip_status,
                "ring_ms": ring_ms,
            },
        )
    )
    if outcome == HANDOVER_ANSWERED:
        await fanout_call_event(
            db,
            organization_id=call.organization_id,
            event_type=WebhookEventType.CALL_FORWARDED.value,
            event_id=call.id,
            data=call_event_data(
                call,
                forward={
                    "node_key": node_key,
                    "contact_id": contact_id,
                    "ring_ms": ring_ms,
                },
            ),
        )
    await db.commit()
