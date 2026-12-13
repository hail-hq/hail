"""The call flow snapshot read from the database, and loop guard 1
(hailhq.core.flow_runtime)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from hailhq.core import call_flows
from hailhq.core.flow_runtime import caller_forwards, first_step, snapshot_flow
from hailhq.core.models import Agent, Contact, PhoneNumber
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

HAIL_NUMBER = "+14155550100"
CALLER_NUMBER = "+14155550177"


@pytest.fixture()
async def org_id(async_session: AsyncSession) -> uuid.UUID:
    org_id, _key, _plain = await insert_org_and_key(async_session)
    return org_id


async def _agent(session: AsyncSession, org_id: uuid.UUID) -> Agent:
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Help the caller.",
        first_message="Hi.",
        voice_config={"voice_id": "v9"},
        tools=["end_call"],
        max_duration_seconds=900,
    )
    session.add(agent)
    await session.commit()
    return agent


async def _contact(session: AsyncSession, org_id: uuid.UUID) -> Contact:
    row = Contact(organization_id=org_id, name="Sam Lee", phone_e164="+14155550111")
    session.add(row)
    await session.commit()
    return row


def _ring_node(key: str, targets: list[str]) -> FlowNodeIn:
    return FlowNodeIn(
        key=key, kind="ring", ring_seconds=20, answer_check="press_1", targets=targets
    )


def _forward_flow(target: str) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            _ring_node("ring", [target]),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
            FlowEdgeIn(from_key="ring", to_key="end", kind="no_answer"),
        ],
    )


def _handover_flow(agent_id: uuid.UUID, target: str) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="desk", kind="agent", agent_id=agent_id),
            _ring_node("people", [target]),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="desk", kind="next"),
            FlowEdgeIn(from_key="desk", to_key="people", kind="handover"),
        ],
    )


async def test_snapshot_of_saved_flow(async_session, org_id, add_phone_number):
    number = await add_phone_number(async_session, org_id, e164=HAIL_NUMBER)
    contact = await _contact(async_session, org_id)
    await call_flows.replace_flow(async_session, number, _forward_flow(str(contact.id)))
    await async_session.commit()

    snap = await snapshot_flow(async_session, number)
    assert snap is not None
    assert snap.version == 1
    ring = first_step(snap)
    assert ring.kind == "ring"
    assert ring.targets == (str(contact.id),)


async def test_snapshot_from_voice_agent_id_without_flow(
    async_session, org_id, add_phone_number
):
    number = await add_phone_number(async_session, org_id, e164=HAIL_NUMBER)
    agent = await _agent(async_session, org_id)
    # A row written by an older API: the agent column with no flow.
    number.voice_agent_id = agent.id
    await async_session.commit()

    snap = await snapshot_flow(async_session, number)
    assert snap is not None
    step = first_step(snap)
    assert (step.kind, step.agent_id) == ("agent", agent.id)


async def test_snapshot_none_without_flow_or_agent(
    async_session, org_id, add_phone_number
):
    number = await add_phone_number(async_session, org_id, e164=HAIL_NUMBER)
    assert await snapshot_flow(async_session, number) is None


async def test_caller_forwards_true_for_hail_number_with_forward_ring(
    async_session, org_id, add_phone_number
):
    number = await add_phone_number(async_session, org_id, e164=CALLER_NUMBER)
    contact = await _contact(async_session, org_id)
    await call_flows.replace_flow(async_session, number, _forward_flow(str(contact.id)))
    await async_session.commit()
    assert await caller_forwards(async_session, CALLER_NUMBER) is True


async def test_caller_forwards_false_for_handover_ring_only(
    async_session, org_id, add_phone_number
):
    number = await add_phone_number(async_session, org_id, e164=CALLER_NUMBER)
    agent = await _agent(async_session, org_id)
    contact = await _contact(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, _handover_flow(agent.id, str(contact.id))
    )
    await async_session.commit()
    assert await caller_forwards(async_session, CALLER_NUMBER) is False


async def test_caller_forwards_false_for_released_number(
    async_session, org_id, add_phone_number
):
    number = await add_phone_number(async_session, org_id, e164=CALLER_NUMBER)
    contact = await _contact(async_session, org_id)
    await call_flows.replace_flow(async_session, number, _forward_flow(str(contact.id)))
    number.provisioning_state = "released"
    number.released_at = datetime.now(timezone.utc)
    await async_session.commit()
    assert await caller_forwards(async_session, CALLER_NUMBER) is False


async def test_caller_forwards_false_for_hidden_or_unknown_caller(async_session):
    assert await caller_forwards(async_session, None) is False
    assert await caller_forwards(async_session, "anonymous") is False
    assert await caller_forwards(async_session, "+14155550199") is False


async def test_caller_forwards_ignores_other_numbers(
    async_session, org_id, add_phone_number
):
    other: PhoneNumber = await add_phone_number(async_session, org_id, e164=HAIL_NUMBER)
    contact = await _contact(async_session, org_id)
    await call_flows.replace_flow(async_session, other, _forward_flow(str(contact.id)))
    await async_session.commit()
    assert await caller_forwards(async_session, CALLER_NUMBER) is False
