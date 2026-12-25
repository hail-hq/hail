"""Call flow storage and inbound registration (hailhq.core.call_flows)."""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.core import call_flows, carrier_routing
from hailhq.core.config import SELF_HOSTED_ORG_ID, settings
from hailhq.core.dsar import delete_recipient_data, export_recipient_data
from hailhq.core.models import (
    Agent,
    CallFlow,
    CallFlowNode,
    CallFlowTarget,
    Contact,
    OrgClosure,
    PhoneCheck,
    PhoneNumber,
)
from hailhq.core.phone_checks import issue_code
from hailhq.core.retention import RETENTION_PERIOD_AFTER_CLOSURE, purge_expired_data
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn
from hailhq.core.secret_cipher import generate_key
from hailhq.core.testing.fixtures import seed_member
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

CONTACT_PHONE = "+14155550111"
MEMBER_PHONE = "+14155550122"


@pytest.fixture()
async def org_id(async_session: AsyncSession) -> uuid.UUID:
    org_id, _key, _plain = await insert_org_and_key(async_session)
    return org_id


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


@pytest.fixture()
async def number(async_session: AsyncSession, org_id, add_phone_number) -> PhoneNumber:
    return await add_phone_number(async_session, org_id, e164="+14155550100")


async def _agent(session: AsyncSession, org_id: uuid.UUID) -> Agent:
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Help the caller.",
        first_message="Hi.",
        ai_disclosure=False,
        ai_disclosure_line="AI for {org}.",
        voice_config={"voice_id": "v9"},
        tools=["end_call"],
        max_duration_seconds=900,
    )
    session.add(agent)
    await session.commit()
    return agent


async def _contact(
    session: AsyncSession,
    org_id: uuid.UUID,
    phone: str | None = CONTACT_PHONE,
    extension: str | None = None,
) -> Contact:
    row = Contact(
        organization_id=org_id, name="Sam Lee", phone_e164=phone, extension=extension
    )
    session.add(row)
    await session.commit()
    return row


async def _check(
    session: AsyncSession,
    org_id: uuid.UUID,
    phone: str,
    *,
    stopped: bool = False,
) -> PhoneCheck:
    now = datetime.now(timezone.utc)
    row = PhoneCheck(
        organization_id=org_id,
        phone_e164=phone,
        method="sms",
        verified_at=now,
        stopped_at=now if stopped else None,
    )
    session.add(row)
    await session.commit()
    return row


def _ring_flow(targets: list[str]) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(
                key="ring",
                kind="ring",
                ring_seconds=20,
                answer_check="press_1",
                targets=targets,
            ),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
            FlowEdgeIn(from_key="ring", to_key="end", kind="no_answer"),
            FlowEdgeIn(from_key="ring", to_key="end", kind="failed"),
        ],
    )


def _end_flow() -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[FlowEdgeIn(from_key="start", to_key="end", kind="next")],
    )


def _sorted(flow) -> dict:
    data = flow.model_dump(exclude={"version"})
    data["nodes"] = sorted(
        (
            {
                k: v
                for k, v in n.items()
                if k not in {"needs_targets", "skipped_targets", "agent_paused"}
            }
            for n in data["nodes"]
        ),
        key=lambda n: n["key"],
    )
    data["edges"] = sorted(data["edges"], key=lambda e: (e["from_key"], e["kind"]))
    return data


async def test_round_trip_and_version(async_session, org_id, number) -> None:
    agent = await _agent(async_session, org_id)
    contact = await _contact(async_session, org_id)
    member = await seed_member(
        async_session, org_id, name="Kai Park", email="kai@example.com"
    )
    flow = FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="desk", kind="agent", agent_id=agent.id),
            FlowNodeIn(
                key="people",
                kind="ring",
                ring_seconds=25,
                answer_check="press_1",
                targets=[f"member:{member}", str(contact.id)],
            ),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="desk", kind="next"),
            FlowEdgeIn(from_key="desk", to_key="people", kind="handover"),
        ],
        layout={"desk": {"x": 10, "y": 20}},
        language="de",
    )
    saved = await call_flows.replace_flow(async_session, number, flow)
    await async_session.commit()
    assert saved.version == 1
    assert number.voice_agent_id == agent.id

    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None
    assert out.version == 1
    assert _sorted(out) == _sorted(flow)
    # Targets keep their order.
    people = next(n for n in out.nodes if n.key == "people")
    assert people.targets == [f"member:{member}", str(contact.id)]

    await call_flows.replace_flow(async_session, number, flow)
    await async_session.commit()
    again = await call_flows.load_flow(async_session, number.id)
    assert again is not None and again.version == 2
    # The old rows were replaced, not added to.
    nodes = await async_session.scalar(
        select(func.count())
        .select_from(CallFlowNode)
        .where(CallFlowNode.flow_id == saved.id)
    )
    assert nodes == 3


async def test_load_flow_none_without_flow(async_session, number) -> None:
    assert await call_flows.load_flow(async_session, number.id) is None


async def test_answer_check_defaults_to_press_1(async_session, org_id, number) -> None:
    contact = await _contact(async_session, org_id)
    flow = _ring_flow([str(contact.id)])
    flow.nodes[1].answer_check = None
    await call_flows.replace_flow(async_session, number, flow)
    await async_session.commit()
    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None
    assert next(n for n in out.nodes if n.kind == "ring").answer_check == "press_1"


async def test_voice_agent_id_follows_start_agent(
    async_session, org_id, number
) -> None:
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    assert number.voice_agent_id == agent.id
    await call_flows.replace_flow(async_session, number, _end_flow())
    assert number.voice_agent_id is None


async def test_delete_flow_clears_voice_agent(async_session, org_id, number) -> None:
    agent = await _agent(async_session, org_id)
    saved = await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    await async_session.commit()
    assert await call_flows.delete_flow(async_session, number) is True
    # No stale flow row stays in the session.
    assert saved not in async_session
    await async_session.commit()
    assert number.voice_agent_id is None
    assert await call_flows.load_flow(async_session, number.id) is None
    assert await call_flows.delete_flow(async_session, number) is False


async def test_agent_flow_is_plain() -> None:
    agent_id = uuid.uuid4()
    flow = call_flows.agent_flow(agent_id)
    assert call_flows.is_plain_agent_flow(flow)
    assert call_flows.start_agent(flow) == agent_id
    assert call_flows.check_graph(flow) == []


async def test_agent_flow_in_another_language_is_plain() -> None:
    """Only ring step lines use the language: a plain flow stays plain."""
    flow = call_flows.agent_flow(uuid.uuid4()).model_copy(update={"language": "fr"})
    assert call_flows.is_plain_agent_flow(flow)


async def test_edge_to_missing_step_refused(async_session, number) -> None:
    flow = _end_flow()
    flow.edges.append(FlowEdgeIn(from_key="start", to_key="gone", kind="next"))
    with pytest.raises(ValueError):
        await call_flows.replace_flow(async_session, number, flow)
    rows = await async_session.scalar(
        select(func.count())
        .select_from(CallFlow)
        .where(CallFlow.phone_number_id == number.id)
    )
    assert rows == 0


@pytest.mark.parametrize("bad", ["not-a-uuid", "member:nope", ""])
async def test_bad_target_id_refused(async_session, org_id, number, bad) -> None:
    with pytest.raises(call_flows.FlowSaveError) as err:
        await call_flows.replace_flow(async_session, number, _ring_flow([bad]))
    assert err.value.field == "targets"


async def test_agent_flow_registers_then_unregisters_after_agent_delete(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    assert number.inbound_registered_at is not None
    inbound_hooks["attach"].assert_awaited_once()
    livekit_mock.add_inbound_number.assert_awaited_once_with("ST_in_tw", "+14155550100")

    # Found before the delete: the FK clears the node's agent.
    found = await call_flows.numbers_using(
        async_session, organization_id=org_id, agent_id=agent.id
    )
    assert found == [number.id]
    await async_session.execute(delete(Agent).where(Agent.id == agent.id))
    await async_session.commit()
    await call_flows.refresh_number_ids(async_session, livekit_mock, found)
    await async_session.commit()
    await async_session.refresh(number)
    assert number.inbound_registered_at is None
    inbound_hooks["detach"].assert_awaited_once()
    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None
    # The database cleared the deleted agent's id; load_flow sees it.
    assert next(n for n in out.nodes if n.kind == "agent").agent_id is None
    livekit_mock.remove_inbound_number.assert_any_await("ST_in_tw", "+14155550100")


async def test_no_flow_unregisters(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await call_flows.delete_flow(async_session, number)
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    assert number.inbound_registered_at is None


async def test_ring_with_stopped_check_needs_targets_and_unregisters(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    contact = await _contact(async_session, org_id)
    check = await _check(async_session, org_id, CONTACT_PHONE)
    await call_flows.replace_flow(async_session, number, _ring_flow([str(contact.id)]))
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    assert number.inbound_registered_at is not None
    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None
    ring = next(n for n in out.nodes if n.kind == "ring")
    assert ring.needs_targets is False

    check.stopped_at = datetime.now(timezone.utc)
    await async_session.commit()
    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None
    ring = next(n for n in out.nodes if n.kind == "ring")
    assert ring.needs_targets is True
    assert all(not n.needs_targets for n in out.nodes if n.kind != "ring")
    ids = await call_flows.numbers_using(
        async_session, organization_id=org_id, phone_e164=CONTACT_PHONE
    )
    await call_flows.refresh_number_ids(async_session, livekit_mock, ids)
    await async_session.commit()
    assert number.inbound_registered_at is None


async def test_dialable_targets(async_session, org_id) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    verified = await _contact(async_session, org_id)
    await _check(async_session, org_id, CONTACT_PHONE)
    unchecked = await _contact(async_session, org_id, phone="+14155550133")
    extension_only = await _contact(async_session, org_id, phone=None, extension="204")
    foreign = await _contact(async_session, other_org)
    member = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    await _check(async_session, org_id, MEMBER_PHONE)
    no_phone_member = await seed_member(
        async_session, org_id, name="Ana Ruiz", email="ana@example.com"
    )
    wire = [
        f"member:{member}",
        str(unchecked.id),
        str(verified.id),
        str(extension_only.id),
        str(foreign.id),
        f"member:{no_phone_member}",
        f"member:{uuid.uuid4()}",
        "garbage",
    ]
    kept = await call_flows.dialable_targets(
        async_session, org_id, wire, extensions=True
    )
    assert kept == [f"member:{member}", str(verified.id), str(extension_only.id)]
    # Where an extension cannot be rung (a forward ring, or a number that is
    # not on a phone system), an extension-only person does not count.
    kept = await call_flows.dialable_targets(
        async_session, org_id, wire, extensions=False
    )
    assert kept == [f"member:{member}", str(verified.id)]


async def test_forward_ring_to_an_extension_only_person_needs_targets(
    async_session, org_id, number
) -> None:
    """A forward ring rings phone numbers only: a person with only an
    extension leaves the ring with nobody to ring, so the flow cannot
    answer (and the last agent may not be deleted from under it)."""
    contact = await _contact(async_session, org_id, phone=None, extension="204")
    await call_flows.replace_flow(async_session, number, _ring_flow([str(contact.id)]))
    await async_session.commit()
    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None
    ring = next(n for n in out.nodes if n.kind == "ring")
    assert ring.needs_targets is True
    assert await call_flows.flow_can_answer(async_session, number) is False


async def test_numbers_using_finds_flows_by_target(
    async_session, org_id, number, add_phone_number, livekit_mock, inbound_hooks
) -> None:
    other_number = await add_phone_number(async_session, org_id, e164="+14155550199")
    contact = await _contact(async_session, org_id)
    member = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    await call_flows.replace_flow(async_session, number, _ring_flow([str(contact.id)]))
    await call_flows.replace_flow(
        async_session, other_number, _ring_flow([f"member:{member}"])
    )
    await async_session.commit()

    assert await call_flows.numbers_using(
        async_session, organization_id=org_id, contact_id=contact.id
    ) == [number.id]
    assert await call_flows.numbers_using(
        async_session, organization_id=org_id, user_id=member
    ) == [other_number.id]
    assert await call_flows.numbers_using(
        async_session, organization_id=org_id, phone_e164=MEMBER_PHONE
    ) == [other_number.id]
    # Another workspace's flows are never touched.
    assert (
        await call_flows.numbers_using(
            async_session, organization_id=uuid.uuid4(), contact_id=contact.id
        )
        == []
    )

    # The member's phone gets a check: the flow can now answer.
    await _check(async_session, org_id, MEMBER_PHONE)
    ids = await call_flows.numbers_using(
        async_session, organization_id=org_id, user_id=member
    )
    await call_flows.refresh_number_ids(async_session, livekit_mock, ids)
    await async_session.commit()
    assert other_number.inbound_registered_at is not None
    assert number.inbound_registered_at is None


async def test_refresh_without_livekit(async_session, org_id, number) -> None:
    agent = await _agent(async_session, org_id)
    # No change needed: an unregistered number with no flow.
    await call_flows.refresh_registration(async_session, None, number)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    with pytest.raises(call_flows.InboundNotConfigured):
        await call_flows.refresh_registration(async_session, None, number)


async def test_target_rows_stored_by_kind(async_session, org_id, number) -> None:
    contact = await _contact(async_session, org_id)
    member = await seed_member(
        async_session, org_id, name="Kai Park", email="kai@example.com"
    )
    await call_flows.replace_flow(
        async_session, number, _ring_flow([str(contact.id), f"member:{member}"])
    )
    await async_session.commit()
    rows = (
        await async_session.execute(
            select(
                CallFlowTarget.contact_id,
                CallFlowTarget.user_id,
                CallFlowTarget.position,
            )
            .join(CallFlowNode, CallFlowNode.id == CallFlowTarget.node_id)
            .join(CallFlow, CallFlow.id == CallFlowNode.flow_id)
            .where(CallFlow.phone_number_id == number.id)
            .order_by(CallFlowTarget.position)
        )
    ).all()
    assert rows == [(contact.id, None, 0), (None, member, 1)]


async def _flow_rows(session: AsyncSession, number_id: uuid.UUID) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(CallFlow)
        .where(CallFlow.phone_number_id == number_id)
    )


async def test_foreign_agent_refused(async_session, org_id, number) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    foreign = await _agent(async_session, other_org)
    with pytest.raises(call_flows.FlowSaveError) as err:
        await call_flows.replace_flow(
            async_session, number, call_flows.agent_flow(foreign.id)
        )
    assert err.value.key == "agent"
    assert err.value.field == "agent_id"
    assert await _flow_rows(async_session, number.id) == 0
    assert number.voice_agent_id is None


async def test_foreign_contact_refused(async_session, org_id, number) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    foreign = await _contact(async_session, other_org)
    with pytest.raises(call_flows.FlowSaveError) as err:
        await call_flows.replace_flow(
            async_session, number, _ring_flow([str(foreign.id)])
        )
    assert err.value.key == "ring"
    assert err.value.field == "targets"
    assert await _flow_rows(async_session, number.id) == 0


async def test_foreign_member_refused(async_session, org_id, number) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    member = await seed_member(
        async_session, other_org, name="Kai Park", email="kai@example.com"
    )
    with pytest.raises(call_flows.FlowSaveError) as err:
        await call_flows.replace_flow(
            async_session, number, _ring_flow([f"member:{member}"])
        )
    assert err.value.field == "targets"
    assert await _flow_rows(async_session, number.id) == 0


async def test_foreign_ids_leave_existing_flow(async_session, org_id, number) -> None:
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    await async_session.commit()
    with pytest.raises(call_flows.FlowSaveError):
        await call_flows.replace_flow(
            async_session, number, call_flows.agent_flow(uuid.uuid4())
        )
    out = await call_flows.load_flow(async_session, number.id)
    assert out is not None and out.version == 1
    assert number.voice_agent_id == agent.id


async def test_duplicate_keys_refused(async_session, number) -> None:
    flow = FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="start", kind="end"),
        ],
        edges=[FlowEdgeIn(from_key="start", to_key="start", kind="next")],
    )
    with pytest.raises(call_flows.FlowSaveError) as err:
        await call_flows.replace_flow(async_session, number, flow)
    assert err.value.key == "start"
    # A rule about the step as a whole names no field.
    assert err.value.field is None
    assert await _flow_rows(async_session, number.id) == 0


async def test_refresh_number_ids_commits_per_number(
    async_session, org_id, add_phone_number, livekit_mock, inbound_hooks
) -> None:
    agent = await _agent(async_session, org_id)
    a = await add_phone_number(async_session, org_id, e164="+14155550141")
    b = await add_phone_number(async_session, org_id, e164="+14155550142")
    for n in (a, b):
        await call_flows.replace_flow(async_session, n, call_flows.agent_flow(agent.id))
    await async_session.commit()
    first, second = sorted([a, b], key=lambda n: n.id)
    first_id, second_id, second_e164 = first.id, second.id, second.e164

    async def _add(trunk_id: str, e164: str) -> None:
        if e164 == second_e164:
            raise RuntimeError("LiveKit refused the number")

    livekit_mock.add_inbound_number.side_effect = _add
    failed = await call_flows.refresh_number_ids(
        async_session, livekit_mock, [second_id, first_id]
    )
    assert failed == [second_id]
    # A fresh read: the first number's registration was committed.
    await async_session.rollback()
    rows = dict(
        (
            await async_session.execute(
                select(PhoneNumber.id, PhoneNumber.inbound_registered_at).where(
                    PhoneNumber.id.in_([first_id, second_id])
                )
            )
        ).all()
    )
    assert rows[first_id] is not None
    assert rows[second_id] is None


async def test_same_person_twice_on_a_ring_step_refused(
    async_session, org_id, number
) -> None:
    contact = await _contact(async_session, org_id)
    # The same id written two ways is still one person.
    flow = _ring_flow([str(contact.id), str(contact.id).upper()])
    with pytest.raises(call_flows.FlowSaveError) as err:
        await call_flows.replace_flow(async_session, number, flow)
    assert err.value.key == "ring"
    assert err.value.msg == call_flows.DUPLICATE_TARGET
    # The rule names its field, so the 422 marks the people to ring.
    assert err.value.field == "targets"
    assert await _flow_rows(async_session, number.id) == 0


async def test_refresh_number_ids_skips_any_failed_number(
    async_session, org_id, add_phone_number, livekit_mock, inbound_hooks, monkeypatch
) -> None:
    """Not only a carrier or LiveKit error: a database error on one number
    is rolled back and logged, and the others go on."""
    agent = await _agent(async_session, org_id)
    a = await add_phone_number(async_session, org_id, e164="+14155550143")
    b = await add_phone_number(async_session, org_id, e164="+14155550144")
    for n in (a, b):
        await call_flows.replace_flow(async_session, n, call_flows.agent_flow(agent.id))
    await async_session.commit()
    first, second = sorted([a, b], key=lambda n: n.id)
    first_id, second_id = first.id, second.id
    real = call_flows.refresh_registration

    async def _refresh(db, lk, number, **kwargs):
        if number.id == first_id:
            raise RuntimeError("database went away")
        return await real(db, lk, number, **kwargs)

    monkeypatch.setattr(call_flows, "refresh_registration", _refresh)
    failed = await call_flows.refresh_number_ids(
        async_session, livekit_mock, [first_id, second_id]
    )
    assert failed == [first_id]
    assert not await _is_registered(async_session, first_id)
    assert await _is_registered(async_session, second_id)


async def _registered_ring_number(
    session: AsyncSession, number: PhoneNumber, target: str, livekit_mock
) -> None:
    await call_flows.replace_flow(session, number, _ring_flow([target]))
    await call_flows.refresh_registration(session, livekit_mock, number)
    await session.commit()
    assert number.inbound_registered_at is not None


async def _is_registered(session: AsyncSession, number_id: uuid.UUID) -> bool:
    await session.rollback()
    return (
        await session.scalar(
            select(PhoneNumber.inbound_registered_at).where(PhoneNumber.id == number_id)
        )
    ) is not None


async def test_stopping_a_check_unregisters_its_ring_numbers(
    client, async_session, add_phone_number, livekit_mock, inbound_hooks
) -> None:
    org_id, _key, plain = await insert_org_and_key(async_session)
    number = await add_phone_number(async_session, org_id, e164="+14155550100")
    contact = await _contact(async_session, org_id)
    check = await _check(async_session, org_id, CONTACT_PHONE)
    await _registered_ring_number(async_session, number, str(contact.id), livekit_mock)
    number_id, check_id = number.id, check.id
    r = await client.delete(
        f"/phone-checks/{check_id}", headers={"Authorization": f"Bearer {plain}"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "stopped"
    assert not await _is_registered(async_session, number_id)
    inbound_hooks["detach"].assert_awaited_once()


async def test_dsar_delete_unregisters_ring_numbers_of_the_contact(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    contact = await _contact(async_session, org_id)
    await _check(async_session, org_id, CONTACT_PHONE)
    await _registered_ring_number(async_session, number, str(contact.id), livekit_mock)
    number_id = number.id
    summary = await delete_recipient_data(async_session, CONTACT_PHONE, livekit_mock)
    assert summary.contacts_deleted == 1
    assert not await _is_registered(async_session, number_id)


async def test_dsar_delete_without_livekit_still_erases(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    contact = await _contact(async_session, org_id)
    await _check(async_session, org_id, CONTACT_PHONE)
    await _registered_ring_number(async_session, number, str(contact.id), livekit_mock)
    summary = await delete_recipient_data(async_session, CONTACT_PHONE)
    assert summary.contacts_deleted == 1


async def test_retention_purge_unregisters_ring_numbers_of_closed_org(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    """A closed org keeps a number only when its release was refused; its
    ring steps lose their contacts in the purge."""
    contact = await _contact(async_session, org_id)
    await _check(async_session, org_id, CONTACT_PHONE)
    await _registered_ring_number(async_session, number, str(contact.id), livekit_mock)
    number_id = number.id
    now = datetime.now(timezone.utc)
    async_session.add(
        OrgClosure(
            organization_id=org_id,
            closed_at=now - RETENTION_PERIOD_AFTER_CLOSURE - timedelta(days=1),
            source="test",
        )
    )
    await async_session.commit()
    summary = await purge_expired_data(async_session, now, livekit_mock)
    assert summary.contacts_deleted == 1
    assert not await _is_registered(async_session, number_id)


async def _check_count(session: AsyncSession, phone: str, org=None) -> int:
    await session.rollback()
    q = (
        select(func.count())
        .select_from(PhoneCheck)
        .where(PhoneCheck.phone_e164 == phone)
    )
    if org is not None:
        q = q.where(PhoneCheck.organization_id == org)
    return await session.scalar(q)


async def test_confirming_a_new_code_registers_the_number_again(
    client, async_session, add_phone_number, livekit_mock, inbound_hooks, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())
    org_id, _key, plain = await insert_org_and_key(async_session)
    headers = {"Authorization": f"Bearer {plain}"}
    number = await add_phone_number(async_session, org_id, e164="+14155550100")
    contact = await _contact(async_session, org_id)
    check = await _check(async_session, org_id, CONTACT_PHONE)
    await _registered_ring_number(async_session, number, str(contact.id), livekit_mock)
    number_id, check_id = number.id, check.id
    r = await client.delete(f"/phone-checks/{check_id}", headers=headers)
    assert r.status_code == 200, r.text
    assert not await _is_registered(async_session, number_id)
    inbound_hooks["attach"].reset_mock()

    _row, code, _ = await issue_code(async_session, org_id, CONTACT_PHONE, "sms")
    await async_session.commit()
    r = await client.post(
        f"/phone-checks/{check_id}/confirm", json={"code": code}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "verified"
    assert await _is_registered(async_session, number_id)
    inbound_hooks["attach"].assert_awaited_once()


async def test_dsar_export_lists_phone_checks_of_every_workspace(
    async_session, org_id
) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    first = await _check(async_session, org_id, CONTACT_PHONE)
    first.code_hash = "a" * 64
    await async_session.commit()
    await _check(async_session, other_org, CONTACT_PHONE, stopped=True)
    await _check(async_session, org_id, MEMBER_PHONE)
    data = await export_recipient_data(async_session, CONTACT_PHONE)
    rows = data["phone_checks"]
    assert sorted(r["organization_id"] for r in rows) == sorted(
        [str(org_id), str(other_org)]
    )
    assert all(r["phone_e164"] == CONTACT_PHONE for r in rows)
    # The code's hash never leaves the database.
    assert all("code_hash" not in r for r in rows)
    json.dumps(data)


async def test_dsar_erase_deletes_phone_checks_and_unregisters_member_rings(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    member = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    await _check(async_session, org_id, MEMBER_PHONE)
    await _check(async_session, other_org, MEMBER_PHONE, stopped=True)
    await _check(async_session, org_id, CONTACT_PHONE)
    await _registered_ring_number(
        async_session, number, f"member:{member}", livekit_mock
    )
    number_id = number.id
    summary = await delete_recipient_data(async_session, MEMBER_PHONE, livekit_mock)
    assert summary.phone_checks_deleted == 2
    assert await _check_count(async_session, MEMBER_PHONE) == 0
    assert await _check_count(async_session, CONTACT_PHONE) == 1
    # No proof the phone agreed to take calls: the number stops ringing it.
    assert not await _is_registered(async_session, number_id)


async def test_retention_purge_deletes_phone_checks_of_closed_org(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    other_org, _key, _plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    member = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    await _check(async_session, org_id, MEMBER_PHONE)
    await _check(async_session, other_org, MEMBER_PHONE)
    await _registered_ring_number(
        async_session, number, f"member:{member}", livekit_mock
    )
    number_id = number.id
    now = datetime.now(timezone.utc)
    async_session.add(
        OrgClosure(
            organization_id=org_id,
            closed_at=now - RETENTION_PERIOD_AFTER_CLOSURE - timedelta(days=1),
            source="test",
        )
    )
    await async_session.commit()
    await purge_expired_data(async_session, now, livekit_mock)
    assert await _check_count(async_session, MEMBER_PHONE, org_id) == 0
    assert await _check_count(async_session, MEMBER_PHONE, other_org) == 1
    assert not await _is_registered(async_session, number_id)


def _ring_then_agent_flow(target: str, agent_id: uuid.UUID) -> FlowIn:
    """Rings ``target``; the agent answers when no one does. It can answer
    without the target."""
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(
                key="ring",
                kind="ring",
                ring_seconds=20,
                answer_check="press_1",
                targets=[target],
            ),
            FlowNodeIn(key="agent", kind="agent", agent_id=agent_id),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
            FlowEdgeIn(from_key="ring", to_key="agent", kind="no_answer"),
            FlowEdgeIn(from_key="ring", to_key="agent", kind="failed"),
        ],
    )


async def _refused_release_number(
    session: AsyncSession, org_id: uuid.UUID, number: PhoneNumber
) -> uuid.UUID:
    """A closed org's number that is not registered while its flow can
    still answer (a number Hail cannot release keeps its flow)."""
    contact = await _contact(session, org_id)
    await _check(session, org_id, CONTACT_PHONE)
    agent = await _agent(session, org_id)
    await call_flows.replace_flow(
        session, number, _ring_then_agent_flow(str(contact.id), agent.id)
    )
    await session.commit()
    assert number.inbound_registered_at is None
    session.add(
        OrgClosure(
            organization_id=org_id,
            closed_at=datetime.now(timezone.utc)
            - RETENTION_PERIOD_AFTER_CLOSURE
            - timedelta(days=1),
            source="test",
        )
    )
    await session.commit()
    return number.id


async def test_retention_never_registers_a_closed_orgs_number(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    number_id = await _refused_release_number(async_session, org_id, number)
    summary = await purge_expired_data(
        async_session, datetime.now(timezone.utc), livekit_mock
    )
    assert summary.contacts_deleted == 1
    assert not await _is_registered(async_session, number_id)
    livekit_mock.add_inbound_number.assert_not_awaited()
    inbound_hooks["attach"].assert_not_awaited()


async def test_dsar_erase_never_registers_an_unregistered_number(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    number_id = await _refused_release_number(async_session, org_id, number)
    summary = await delete_recipient_data(async_session, CONTACT_PHONE, livekit_mock)
    assert summary.contacts_deleted == 1
    assert not await _is_registered(async_session, number_id)
    livekit_mock.add_inbound_number.assert_not_awaited()
    inbound_hooks["attach"].assert_not_awaited()


# ---------------------------------------------------------------------------
# Re-checks that must never register a number
# ---------------------------------------------------------------------------


async def test_recheck_without_register_never_registers(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    """An open workspace's number whose flow can answer but is not
    registered: a re-check that may not register leaves it off."""
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    await async_session.commit()
    number_id = number.id
    assert number.inbound_registered_at is None

    await call_flows.refresh_registration(
        async_session, livekit_mock, number, allow_register=False
    )
    await async_session.commit()
    # Nothing changes, so a server with no LiveKit settings does not fail.
    await call_flows.refresh_registration(
        async_session, None, number, allow_register=False
    )
    await call_flows.recheck_numbers(
        async_session, livekit_mock, [number_id], allow_register=False
    )
    assert not await _is_registered(async_session, number_id)
    inbound_hooks["attach"].assert_not_awaited()
    livekit_mock.add_inbound_number.assert_not_awaited()


async def test_recheck_without_register_still_unregisters(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    number_id = number.id
    await call_flows.delete_flow(async_session, number)
    await call_flows.recheck_numbers(
        async_session, livekit_mock, [number_id], allow_register=False
    )
    assert not await _is_registered(async_session, number_id)
    inbound_hooks["detach"].assert_awaited_once()


async def test_refresh_never_registers_a_closed_workspaces_number(
    async_session, org_id, number, livekit_mock, inbound_hooks
) -> None:
    agent = await _agent(async_session, org_id)
    await call_flows.replace_flow(
        async_session, number, call_flows.agent_flow(agent.id)
    )
    async_session.add(
        OrgClosure(
            organization_id=org_id,
            closed_at=datetime.now(timezone.utc),
            source="test",
        )
    )
    await async_session.commit()
    number_id = number.id

    await call_flows.refresh_registration(async_session, livekit_mock, number)
    await async_session.commit()
    await call_flows.refresh_number_ids(async_session, livekit_mock, [number_id])
    assert not await _is_registered(async_session, number_id)
    inbound_hooks["attach"].assert_not_awaited()
    livekit_mock.add_inbound_number.assert_not_awaited()


async def test_closed_workspace_rule_matches_retention(async_session, org_id) -> None:
    now = datetime.now(timezone.utc)
    other = uuid.uuid4()
    async_session.add_all(
        [
            OrgClosure(
                organization_id=org_id,
                closed_at=now + timedelta(days=3),
                source="hail_website",
            ),
            OrgClosure(
                organization_id=other,
                closed_at=now - timedelta(days=1),
                source="hail_website",
            ),
            OrgClosure(
                organization_id=SELF_HOSTED_ORG_ID,
                closed_at=now - timedelta(days=1),
                source="hail_website",
            ),
        ]
    )
    await async_session.flush()
    # A future close date does not block registration yet.
    assert not await call_flows._org_closed(async_session, org_id)
    assert await call_flows._org_closed(async_session, other)
    # The self-hosted org is never closed, even with a row.
    assert not await call_flows._org_closed(async_session, SELF_HOSTED_ORG_ID)
    assert not await call_flows._org_closed(async_session, None)
