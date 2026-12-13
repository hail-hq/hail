"""Forward ring outcomes: the call event and the call.forwarded webhook
(hailhq.core.forwards)."""

from __future__ import annotations

import uuid

from hailhq.core.forwards import record_forward
from hailhq.core.models import (
    Call,
    CallEvent,
    Contact,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.webhook_events import WebhookEventType
from sqlalchemy import select


async def _call(s, add_phone_number):
    org = uuid.uuid4()
    number = await add_phone_number(s, org)
    contact = Contact(organization_id=org, name="Kai Park", phone_e164="+14155550161")
    s.add(contact)
    call = Call(
        organization_id=org,
        to_number_id=number.id,
        direction="inbound",
        from_e164="+14155550199",
        to_e164=number.e164,
        status="in_progress",
        provider="twilio",
        voice_config={},
    )
    s.add(call)
    s.add(
        WebhookSubscription(
            organization_id=org,
            target_url="https://example.com/hook",
            event_types=["call.forwarded", "call.transferred"],
            secret_encrypted="x",
        )
    )
    await s.commit()
    return call, contact


async def _events(s, call_id):
    s.expire_all()
    return (
        (
            await s.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "forward"
                )
            )
        )
        .scalars()
        .all()
    )


async def _deliveries(s, event_type):
    return (
        (
            await s.execute(
                select(WebhookDelivery).where(WebhookDelivery.event_type == event_type)
            )
        )
        .scalars()
        .all()
    )


async def test_record_forward_sends_call_forwarded_once(
    async_session, add_phone_number
):
    call, contact = await _call(async_session, add_phone_number)
    call_id, contact_id = call.id, str(contact.id)
    await record_forward(
        async_session,
        call.id,
        node_key="ring",
        contact_id=str(contact.id),
        outcome="no_answer",
        sip_status=480,
        ring_ms=20000,
    )
    for _ in range(2):  # a retry records nothing more
        await record_forward(
            async_session,
            call.id,
            node_key="ring",
            contact_id=str(contact.id),
            outcome="answered",
            sip_status=None,
            ring_ms=4200,
        )
    events = await _events(async_session, call_id)
    assert [e.payload["outcome"] for e in events] == ["no_answer", "answered"]
    answered = events[1].payload
    assert answered == {
        "node_key": "ring",
        "contact_id": contact_id,
        "name": "Kai Park",
        "outcome": "answered",
        "sip_status": None,
        "ring_ms": 4200,
    }
    [delivery] = await _deliveries(async_session, "call.forwarded")
    assert delivery.payload["data"]["forward"] == {
        "node_key": "ring",
        "contact_id": contact_id,
        "ring_ms": 4200,
    }
    assert delivery.payload["data"]["id"] == str(call_id)
    # A forward is not a handover.
    assert await _deliveries(async_session, "call.transferred") == []


async def test_event_types_catalog_lists_call_forwarded(client):
    r = await client.get("/v1/webhooks/event-types")
    assert r.status_code == 200
    by_type = {e["type"]: e for e in r.json()["items"]}
    assert by_type["call.forwarded"] == {
        "type": "call.forwarded",
        "label": "Call forwarded",
        "channel": "Calls",
    }
    assert WebhookEventType("call.forwarded").channel == "Calls"
