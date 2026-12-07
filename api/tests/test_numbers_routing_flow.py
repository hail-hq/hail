"""PATCH /numbers/{id}, number release and agent delete keep the call flow
in step: ``voice_agent_id`` is read and written through the flow."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from hailhq.api.connected_numbers import create_connection, remove_connected_number
from hailhq.api.main import app
from hailhq.api.routes import calls as calls_routes
from hailhq.api.routes import numbers as numbers_routes
from hailhq.core import call_flows, carrier_routing
from hailhq.core.config import settings
from hailhq.core.db import org_lock
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    Agent,
    AuditLog,
    CallFlow,
    CallFlowNode,
    Contact,
    PhoneNumber,
)
from hailhq.core.providers.voice import CarrierNotConfigured, CarrierRequestError
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn
from hailhq.core.secret_cipher import generate_key
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key


@pytest.fixture()
async def org(async_session: AsyncSession):
    org_id, _key, plain = await insert_org_and_key(async_session)
    return org_id, {"Authorization": f"Bearer {plain}"}


@pytest.fixture()
def inbound_hooks(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    """Twilio inbound configured, carrier hooks mocked."""
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    attach, detach = AsyncMock(), AsyncMock()
    monkeypatch.setitem(
        carrier_routing.CARRIERS,
        "twilio",
        dataclasses.replace(
            carrier_routing.CARRIERS["twilio"],
            attach_inbound=attach,
            detach_inbound=detach,
        ),
    )
    return {"attach": attach, "detach": detach}


async def _seed_number(
    session: AsyncSession,
    org_id: uuid.UUID,
    e164: str = "+14155550100",
    resource_id: str = "PN_test",
) -> PhoneNumber:
    pn = PhoneNumber(
        organization_id=org_id,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice", "sms"],
        provider="twilio",
        provider_resource_id=resource_id,
        provisioning_state="active",
    )
    session.add(pn)
    await session.commit()
    await session.refresh(pn)
    return pn


async def _agent(session: AsyncSession, org_id: uuid.UUID) -> uuid.UUID:
    agent = Agent(
        organization_id=org_id,
        name=f"Front desk {uuid.uuid4().hex[:6]}",
        system_prompt="Help the caller.",
        first_message="Hi.",
        voice_config={"voice_id": "v9"},
        tools=["end_call"],
    )
    session.add(agent)
    await session.commit()
    return agent.id


def _end_flow() -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[FlowEdgeIn(from_key="start", to_key="end", kind="next")],
    )


def _handover_flow(agent_id: uuid.UUID, contact_id: uuid.UUID) -> FlowIn:
    """``start -> agent -handover-> ring``. The PUT route refuses ring steps
    for now, so tests write it straight to the store."""
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="desk", kind="agent", agent_id=agent_id),
            FlowNodeIn(
                key="people", kind="ring", ring_seconds=20, targets=[str(contact_id)]
            ),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="desk", kind="next"),
            FlowEdgeIn(from_key="desk", to_key="people", kind="handover"),
        ],
    )


async def _number_row(session: AsyncSession, number_id) -> PhoneNumber:
    session.expire_all()
    return await session.get(PhoneNumber, number_id)


async def _flow_count(session: AsyncSession, number_id) -> int:
    return await session.scalar(
        select(func.count(CallFlow.id)).where(CallFlow.phone_number_id == number_id)
    )


# ---------------------------------------------------------------------------
# PATCH /numbers/{id}
# ---------------------------------------------------------------------------


async def test_patch_agent_writes_template_1(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)

    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_agent_id"] == str(agent)
    assert r.json()["inbound_registered"] is True

    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None
    assert flow.version == 1
    assert call_flows.is_plain_agent_flow(flow)
    assert call_flows.start_agent(flow) == agent
    inbound_hooks["attach"].assert_awaited_once_with("PN_test", "+14155550100")
    livekit_mock.add_inbound_number.assert_awaited_once()

    log = (
        await async_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org_id, AuditLog.action == "number.route"
            )
        )
    ).scalar_one()
    assert log.payload["voice_agent_id"] == str(agent)


async def test_patch_same_agent_twice_changes_nothing(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    for _ in range(2):
        r = await client.patch(
            f"/v1/numbers/{number_id}",
            json={"voice_agent_id": str(agent)},
            headers=headers,
        )
        assert r.status_code == 200, r.text
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 1
    assert inbound_hooks["attach"].await_count == 1
    assert livekit_mock.add_inbound_number.await_count == 1


async def test_patch_other_agent_replaces_the_plain_flow(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    first = await _agent(async_session, org_id)
    second = await _agent(async_session, org_id)
    for agent in (first, second):
        r = await client.patch(
            f"/v1/numbers/{number_id}",
            json={"voice_agent_id": str(agent)},
            headers=headers,
        )
        assert r.status_code == 200, r.text
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 2
    assert call_flows.start_agent(flow) == second
    assert (await _number_row(async_session, number_id)).voice_agent_id == second
    # Still registered: nothing at the carrier changes.
    assert inbound_hooks["attach"].await_count == 1


async def test_patch_other_agent_keeps_the_drawing(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    """A plain flow saved from the console keeps its step names and layout
    when PATCH swaps its agent."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    first = await _agent(async_session, org_id)
    second = await _agent(async_session, org_id)
    layout = {"in": {"x": 10, "y": 20}, "bot": {"x": 10, "y": 120}}
    await call_flows.replace_flow(
        async_session,
        number,
        FlowIn(
            nodes=[
                FlowNodeIn(key="in", kind="start"),
                FlowNodeIn(key="bot", kind="agent", agent_id=first),
            ],
            edges=[FlowEdgeIn(from_key="in", to_key="bot", kind="next")],
            layout=layout,
        ),
    )
    await async_session.commit()

    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(second)},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 2
    assert call_flows.start_agent(flow) == second
    assert sorted(n.key for n in flow.nodes) == ["bot", "in"]
    assert flow.layout == layout


async def test_patch_null_deletes_the_flow(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    r = await client.patch(
        f"/v1/numbers/{number_id}", json={"voice_agent_id": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_agent_id"] is None
    assert r.json()["inbound_registered"] is False
    assert await _flow_count(async_session, number_id) == 0
    inbound_hooks["detach"].assert_awaited_once()
    livekit_mock.remove_inbound_number.assert_awaited_once()


async def test_patch_null_without_a_flow_changes_nothing(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number.id}", json={"voice_agent_id": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    inbound_hooks["detach"].assert_not_awaited()
    livekit_mock.remove_inbound_number.assert_not_awaited()


async def test_patch_sms_agent_only_leaves_the_flow_alone(
    client, org, async_session, inbound_hooks, livekit_mock, sms_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    contact = Contact(organization_id=org_id, name="Sam Lee", phone_e164="+14155550111")
    async_session.add(contact)
    await async_session.commit()
    # A drawn flow: a voice change would be refused, a text change is not.
    await call_flows.replace_flow(
        async_session, number, _handover_flow(agent, contact.id)
    )
    await async_session.commit()

    r = await client.patch(
        f"/v1/numbers/{number_id}", json={"sms_agent_id": str(agent)}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["sms_agent_id"] == str(agent)
    assert r.json()["voice_agent_id"] == str(agent)
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 1
    assert len(flow.nodes) == 3
    inbound_hooks["attach"].assert_not_awaited()
    inbound_hooks["detach"].assert_not_awaited()


# A null on the "end" flow is the value it already shows: allowed (see
# test_patch_echoing_null_on_a_flow_with_no_agent_is_allowed).
@pytest.mark.parametrize(
    "drawn, voice", [("end", "agent"), ("handover", "agent"), ("handover", "null")]
)
async def test_patch_voice_on_a_drawn_flow_is_409(
    client, org, async_session, inbound_hooks, livekit_mock, sms_mock, drawn, voice
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    other = await _agent(async_session, org_id)
    if drawn == "end":
        flow_in = _end_flow()
    else:
        contact = Contact(
            organization_id=org_id, name="Sam Lee", phone_e164="+14155550111"
        )
        async_session.add(contact)
        await async_session.commit()
        flow_in = _handover_flow(agent, contact.id)
    await call_flows.replace_flow(async_session, number, flow_in)
    await async_session.commit()
    before = await _number_row(async_session, number_id)
    voice_before = before.voice_agent_id

    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={
            "voice_agent_id": str(other) if voice == "agent" else None,
            "sms_agent_id": str(other),
        },
        headers=headers,
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == numbers_routes.FLOW_NOT_PLAIN

    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 1
    assert len(flow.nodes) == len(flow_in.nodes)
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == voice_before
    assert row.sms_agent_id is None
    assert row.inbound_registered_at is None
    sms_mock.attach_number.assert_not_awaited()
    sms_mock.ensure_messaging_service.assert_not_awaited()
    inbound_hooks["attach"].assert_not_awaited()
    inbound_hooks["detach"].assert_not_awaited()


async def test_patch_echoing_the_start_agent_on_a_drawn_flow_is_allowed(
    client, org, async_session, inbound_hooks, livekit_mock, sms_mock
) -> None:
    """A client that sends back the voice_agent_id it read keeps its other
    changes: the same agent changes nothing in the flow."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    other = await _agent(async_session, org_id)
    contact = Contact(organization_id=org_id, name="Sam Lee", phone_e164="+14155550111")
    async_session.add(contact)
    await async_session.commit()
    await call_flows.replace_flow(
        async_session, number, _handover_flow(agent, contact.id)
    )
    await async_session.commit()

    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent), "sms_agent_id": str(other)},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_agent_id"] == str(agent)
    assert r.json()["sms_agent_id"] == str(other)
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 1
    assert len(flow.nodes) == 3


async def test_patch_echoing_null_on_a_flow_with_no_agent_is_allowed(
    client, org, async_session, inbound_hooks, livekit_mock, sms_mock
) -> None:
    """A flow with no start agent shows voice_agent_id null. Sending that
    null back changes nothing: the flow stays and the text change is kept."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    other = await _agent(async_session, org_id)
    await call_flows.replace_flow(async_session, number, _end_flow())
    await async_session.commit()

    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": None, "sms_agent_id": str(other)},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_agent_id"] is None
    assert r.json()["sms_agent_id"] == str(other)
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and flow.version == 1
    inbound_hooks["detach"].assert_not_awaited()


async def test_patch_new_agent_keeps_the_flow_language(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    other = await _agent(async_session, org_id)
    flow_in = call_flows.agent_flow(agent).model_copy(update={"language": "de"})
    await call_flows.replace_flow(async_session, number, flow_in)
    await async_session.commit()

    r = await client.patch(
        f"/v1/numbers/{number_id}", json={"voice_agent_id": str(other)}, headers=headers
    )
    assert r.status_code == 200, r.text
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None
    assert (call_flows.start_agent(flow), flow.language) == (other, "de")


async def test_patch_registration_failure_is_plain_and_keeps_nothing(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    inbound_hooks["attach"].side_effect = RuntimeError("carrier down")

    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 502, r.text
    assert r.json()["detail"] == numbers_routes.REGISTRATION_FAILED
    assert await _flow_count(async_session, number_id) == 0
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None


# ---------------------------------------------------------------------------
# Release and agent delete
# ---------------------------------------------------------------------------


async def test_release_deletes_the_flow(
    client, org, async_session, inbound_hooks, livekit_mock, voice_provider_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    r = await client.delete(f"/v1/numbers/{number_id}", headers=headers)
    assert r.status_code == 204, r.text
    assert await _flow_count(async_session, number_id) == 0
    row = await _number_row(async_session, number_id)
    assert row.provisioning_state == "released"
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None


@pytest.mark.parametrize(
    "error", [CarrierNotConfigured(), CarrierRequestError(422)], ids=type
)
async def test_failed_release_deletes_the_flow(
    org,
    async_session,
    inbound_hooks,
    livekit_mock,
    voice_provider_mock,
    error,
) -> None:
    """The customer asked to give the number up: a failed release leaves it
    unrouted, with no flow a re-check could register again."""
    org_id, _headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(async_session, number, call_flows.agent_flow(agent))
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    voice_provider_mock.release_number.side_effect = error

    with pytest.raises((HTTPException, CarrierRequestError)):
        await numbers_routes.release_org_number(async_session, number, livekit_mock)
    assert await _flow_count(async_session, number_id) == 0
    row = await _number_row(async_session, number_id)
    assert row.provisioning_state == "active"
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None


async def test_removing_a_connected_number_deletes_its_flow(
    async_session, org, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())
    org_id, _headers = org
    lk = AsyncMock(spec=LiveKitClient)
    lk.create_pbx_inbound_trunk.return_value = "ST_in"
    lk.create_pbx_outbound_trunk.return_value = "ST_out"
    conn, _ = await create_connection(
        async_session,
        lk,
        organization_id=org_id,
        label="Main office",
        default_region="US",
        pbx_host="pbx.example.com",
    )
    number = PhoneNumber(
        organization_id=org_id,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="pbx",
        sip_connection_id=conn.id,
        provisioning_state="active",
    )
    async_session.add(number)
    await async_session.commit()
    number_id = number.id
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(async_session, number, call_flows.agent_flow(agent))
    await async_session.commit()

    await remove_connected_number(async_session, lk, number)
    assert await _flow_count(async_session, number_id) == 0
    row = await _number_row(async_session, number_id)
    assert row.provisioning_state == "released"
    assert row.voice_agent_id is None


async def test_deleting_the_agent_of_a_flow_unregisters_the_number(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    r = await client.delete(f"/v1/agents/{agent}", headers=headers)
    assert r.status_code == 204, r.text
    inbound_hooks["detach"].assert_awaited_once()
    livekit_mock.remove_inbound_number.assert_awaited_once()
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None
    # The flow stays; its agent step has no agent now.
    node = (
        await async_session.execute(
            select(CallFlowNode)
            .join(CallFlow, CallFlow.id == CallFlowNode.flow_id)
            .where(CallFlow.phone_number_id == number_id, CallFlowNode.kind == "agent")
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert node.agent_id is None
    log = (
        await async_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org_id, AuditLog.action == "agent.delete"
            )
        )
    ).scalar_one()
    assert log.payload["numbers_detached"] == 1


async def test_deleting_an_agent_of_a_registered_flow_needs_livekit(
    client, org, async_session, inbound_hooks, livekit_mock, monkeypatch
) -> None:
    """A server with no LiveKit settings refuses with 503 and deletes
    nothing, when a number it would have to unregister is registered."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number.id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    app.dependency_overrides.pop(calls_routes.get_livekit_optional, None)
    monkeypatch.setattr(calls_routes, "_livekit_singleton", None)
    for name in ("livekit_url", "livekit_api_key", "livekit_api_secret"):
        monkeypatch.setattr(settings, name, "")
    for name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        monkeypatch.delenv(name, raising=False)

    r = await client.delete(f"/v1/agents/{agent}", headers=headers)
    assert r.status_code == 503, r.text
    async_session.expire_all()
    assert await async_session.get(Agent, agent) is not None


async def test_deleting_an_agent_unregisters_a_drawn_flow_that_used_it(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    contact = Contact(organization_id=org_id, name="Sam Lee", phone_e164="+14155550111")
    async_session.add(contact)
    await async_session.commit()
    await call_flows.replace_flow(
        async_session, number, _handover_flow(agent, contact.id)
    )
    await async_session.commit()
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    assert (await _number_row(async_session, number_id)).inbound_registered_at

    r = await client.delete(f"/v1/agents/{agent}", headers=headers)
    assert r.status_code == 204, r.text
    row = await _number_row(async_session, number_id)
    assert row.inbound_registered_at is None
    inbound_hooks["detach"].assert_awaited_once()


async def test_agent_delete_unregister_failure_is_502_and_deletes_nothing(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    """As PUT /call-flow: a failed unregister keeps the agent, the flow and
    the registration, and a retry finishes the delete."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    inbound_hooks["detach"].side_effect = RuntimeError("carrier down")
    r = await client.delete(f"/v1/agents/{agent}", headers=headers)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert "+14155550100" in detail and "Try again" in detail
    assert "carrier down" not in detail
    async_session.expire_all()
    assert await async_session.get(Agent, agent) is not None
    row = await _number_row(async_session, number_id)
    assert row.inbound_registered_at is not None
    assert row.voice_agent_id == agent
    flow = await call_flows.load_flow(async_session, number_id)
    assert flow is not None and call_flows.start_agent(flow) == agent

    inbound_hooks["detach"].side_effect = None
    r = await client.delete(f"/v1/agents/{agent}", headers=headers)
    assert r.status_code == 204, r.text
    row = await _number_row(async_session, number_id)
    assert row.inbound_registered_at is None


async def test_patch_null_unregister_failure_keeps_the_flow(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    r = await client.patch(
        f"/v1/numbers/{number_id}",
        json={"voice_agent_id": str(agent)},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    inbound_hooks["detach"].side_effect = RuntimeError("carrier down")
    r = await client.patch(
        f"/v1/numbers/{number_id}", json={"voice_agent_id": None}, headers=headers
    )
    assert r.status_code == 502, r.text
    assert r.json()["detail"] == numbers_routes.REGISTRATION_FAILED
    assert await _flow_count(async_session, number_id) == 1
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == agent
    assert row.inbound_registered_at is not None


async def test_refresh_waits_for_a_routing_change_and_keeps_its_registration(
    org, async_session, session_factory, inbound_hooks, livekit_mock
) -> None:
    """The re-check after an agent delete runs under the workspace lock: a
    PATCH or flow save that points the number at another agent meanwhile is
    seen, and the number stays registered."""
    org_id, _headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    first = await _agent(async_session, org_id)
    second = await _agent(async_session, org_id)
    await call_flows.replace_flow(async_session, number, call_flows.agent_flow(first))
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    # The agent delete: its flow step loses the agent, the number is still
    # registered until the re-check.
    await async_session.execute(delete(Agent).where(Agent.id == first))
    await async_session.commit()
    inbound_hooks["attach"].reset_mock()

    async with session_factory() as writer, session_factory() as checker:
        # A routing change holds the lock and has written agent B.
        await org_lock(writer, org_id)
        row = await writer.get(PhoneNumber, number_id)
        await call_flows.replace_flow(writer, row, call_flows.agent_flow(second))
        check = asyncio.create_task(
            call_flows.refresh_number_ids(checker, livekit_mock, [number_id])
        )
        await asyncio.sleep(0.5)
        assert not check.done()
        await writer.commit()
        assert await check == []

    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == second
    assert row.inbound_registered_at is not None
    inbound_hooks["detach"].assert_not_awaited()


async def test_agent_delete_failing_on_a_later_number_registers_the_first_again(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    """The agent stays after a 502, so a number unregistered in an earlier
    pass of the same request can answer again: it is registered again."""
    org_id, headers = org
    agent = await _agent(async_session, org_id)
    ids = []
    for e164, resource in (("+14155550100", "PN_a"), ("+14155550101", "PN_b")):
        number = await _seed_number(async_session, org_id, e164, resource)
        ids.append(number.id)
        r = await client.patch(
            f"/v1/numbers/{number.id}",
            json={"voice_agent_id": str(agent)},
            headers=headers,
        )
        assert r.status_code == 200, r.text
    assert inbound_hooks["attach"].await_count == 2

    calls = {"n": 0}

    async def detach(resource_id, e164):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("carrier down")

    inbound_hooks["detach"].side_effect = detach
    r = await client.delete(f"/v1/agents/{agent}", headers=headers)
    assert r.status_code == 502, r.text
    assert calls["n"] == 2
    async_session.expire_all()
    assert await async_session.get(Agent, agent) is not None
    for number_id in ids:
        row = await _number_row(async_session, number_id)
        assert row.inbound_registered_at is not None
        assert row.voice_agent_id == agent
    # The first number was taken off, then registered again.
    assert inbound_hooks["attach"].await_count == 3
