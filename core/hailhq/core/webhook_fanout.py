"""Fan-out service: enqueue webhook_deliveries rows for one email event.

The delivery worker does the POSTing; this service only writes the rows.
One row is created per active org-wide ``WebhookSubscription`` whose
``event_types`` includes the fired event. Each row is stamped with the
source ``email_domain_id`` (when known) so the worker can emit the
informational ``X-Hail-Email-Domain`` header; routing is purely by
subscription.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from hailhq.core.call_failures import call_failure_message
from hailhq.core.models import Call, WebhookDelivery, WebhookSubscription
from hailhq.core.schemas import BROWSER, caller_hidden_reason
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "build_event_data",
    "build_suppressed_event_data",
    "call_event_data",
    "fanout_call_event",
    "fanout_email_event",
    "fanout_sms_event",
    "transport_data",
]


def build_suppressed_event_data(
    *,
    email_id: str,
    email_domain: str | None,
    from_address: str,
    to_addresses: list[str],
    subject: str,
    message_id: str | None,
    reason: str,
) -> dict[str, Any]:
    """``data`` for an ``email.received.suppressed`` event (one per reason)."""
    return {
        "id": email_id,
        "direction": "inbound",
        "email_domain": email_domain,
        "from_address": from_address,
        "to_addresses": to_addresses,
        "subject": subject,
        "message_id": message_id,
        "reason": reason,
    }


def build_event_data(
    *,
    email_id: str,
    direction: str,
    from_address: str,
    to_addresses: list[str],
    subject: str,
    message_id: str | None,
    in_reply_to: str | None,
    spam_verdict: str | None,
    virus_verdict: str | None,
    spf_verdict: str | None,
    dkim_verdict: str | None,
    dmarc_verdict: str | None,
    raw_url: str | None,
    attachments: list[dict[str, Any]],
    email_domain: str | None = None,
    email_inbox: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": email_id,
        "direction": direction,
        "email_domain": email_domain,
        # The email inbox the mail came to ({id, name, address}), or None.
        "email_inbox": email_inbox,
        "from_address": from_address,
        "to_addresses": to_addresses,
        "subject": subject,
        "message_id": message_id,
        "in_reply_to": in_reply_to,
        "spam_verdict": spam_verdict,
        "virus_verdict": virus_verdict,
        "spf_verdict": spf_verdict,
        "dkim_verdict": dkim_verdict,
        "dmarc_verdict": dmarc_verdict,
        "raw_url": raw_url,
        "attachments": attachments,
    }


async def fanout_email_event(
    db: AsyncSession,
    *,
    organization_id: UUID,
    email_domain_id: UUID | None,
    event_type: str,
    event_id: UUID,
    data: dict[str, Any],
    changed_before: datetime | None = None,
) -> int:
    """Insert delivery rows. Returns the number inserted. With
    ``changed_before``, only subscriptions created or last changed at or
    before that time get one."""
    inserted = 0

    stmt = select(WebhookSubscription).where(
        WebhookSubscription.organization_id == organization_id,
        WebhookSubscription.status == "active",
    )
    if changed_before is not None:
        stmt = stmt.where(WebhookSubscription.updated_at <= changed_before)
    subs = (await db.execute(stmt)).scalars().all()
    for sub in subs:
        if event_type not in (sub.event_types or []):
            continue
        db.add(
            WebhookDelivery(
                subscription_id=sub.id,
                email_domain_id=email_domain_id,
                event_type=event_type,
                event_id=event_id,
                payload=_payload(organization_id, data),
            )
        )
        inserted += 1

    if inserted:
        await db.flush()
    return inserted


async def fanout_sms_event(
    db: AsyncSession,
    *,
    organization_id: UUID,
    event_type: str,
    event_id: UUID,
    data: dict[str, Any],
) -> int:
    """Insert one WebhookDelivery row per active subscription whose
    event_types includes event_type. Thin SMS-shaped wrapper around the
    same delivery mechanism fanout_email_event uses — email_domain_id is
    always None here (SMS has no domain concept)."""
    return await fanout_email_event(
        db,
        organization_id=organization_id,
        email_domain_id=None,
        event_type=event_type,
        event_id=event_id,
        data=data,
    )


def caller_hidden_data(direction: str, metadata: dict | None) -> dict[str, str]:
    """The ``caller_hidden_reason`` entry of a ``call.*`` event's ``data``:
    empty unless Hail hid the caller. For events built without a ``Call``."""
    reason = caller_hidden_reason(direction, metadata)
    return {} if reason is None else {"caller_hidden_reason": reason}


def transport_data(transport: str) -> dict[str, str]:
    """The event field that marks a conversation from the browser, which has
    no numbers. A phone call's events have no such field."""
    return {"transport": transport} if transport == BROWSER else {}


def call_event_data(call: Call, **extra: Any) -> dict[str, Any]:
    """The ``data`` object of every ``call.*`` event: id and status, plus the
    fields that tell an inbound call from an outbound one. ``end_reason`` is
    included only once the call is terminal, ``caller_hidden_reason`` only
    when Hail hid the caller."""
    data: dict[str, Any] = {
        "id": str(call.id),
        "status": call.status,
        "direction": call.direction,
        "from": call.from_e164,
        "to": call.to_e164,
        "agent_id": str(call.agent_id) if call.agent_id else None,
    }
    if call.end_reason is not None:
        data["end_reason"] = call.end_reason
    data.update(transport_data(call.transport))
    data.update(caller_hidden_data(call.direction, call.metadata_))
    data.update(extra)
    if data["status"] == "failed":
        data["failure_message"] = call_failure_message(
            data["status"], call.metadata_ or {}, data.get("end_reason")
        )
    return data


async def fanout_call_event(
    db: AsyncSession,
    *,
    organization_id: UUID,
    event_type: str,
    event_id: UUID,
    data: dict[str, Any],
    changed_before: datetime | None = None,
) -> int:
    """Insert one WebhookDelivery row per active subscription whose
    event_types includes event_type. Thin call-shaped wrapper around the
    same delivery mechanism fanout_email_event uses — email_domain_id is
    always None here (calls have no domain concept)."""
    return await fanout_email_event(
        db,
        organization_id=organization_id,
        email_domain_id=None,
        event_type=event_type,
        event_id=event_id,
        data=data,
        changed_before=changed_before,
    )


def _payload(organization_id: UUID, data: dict[str, Any]) -> dict[str, Any]:
    # The worker assembles the §5.2 envelope (id, type, api_version,
    # created_at) at send time via build_event_payload. We persist only
    # the org + data it needs. event_type lives on the delivery row.
    return {
        "organization_id": str(organization_id),
        "data": data,
    }
