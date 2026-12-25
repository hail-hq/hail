"""Call flow routes: GET/PUT/DELETE /numbers/{id}/call-flow."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.api.connected_numbers import create_connection
from hailhq.api.main import app
from hailhq.api.routes import call_flows as call_flows_routes
from hailhq.api.routes import calls as calls_routes
from hailhq.api.routes import contacts as contacts_routes
from hailhq.api.routes import phone_checks as phone_checks_routes
from hailhq.api.routes.call_flows import (
    FLOW_CHANGED,
    NO_VOICE,
    PBX_ONLY_AGENT,
    check_targets,
)
from hailhq.api.routes.numbers import REGISTRATION_FAILED
from hailhq.core import call_flows, carrier_routing
from hailhq.core.call_flows import (
    BAD_TARGET_ID,
    FOREIGN_AGENT,
    FOREIGN_TARGET,
    NOT_AVAILABLE_YET,
)
from hailhq.core.compliance_gate import GateResult
from hailhq.core.config import settings
from hailhq.core.db import get_session, org_lock
from hailhq.core.handover import handover_targets
from hailhq.core.models import Agent, AuditLog, Contact, PhoneCheck, PhoneNumber
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn
from hailhq.core.secret_cipher import generate_key
from hailhq.core.testing.fixtures import seed_member
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

CONTACT_PHONE = "+14155550111"
MEMBER_PHONE = "+14155550122"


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
    capabilities=("voice", "sms"),
    e164: str = "+14155550100",
    state: str = "active",
) -> PhoneNumber:
    pn = PhoneNumber(
        organization_id=org_id,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=list(capabilities),
        provider="twilio",
        provider_resource_id="PN_test",
        provisioning_state=state,
    )
    session.add(pn)
    await session.commit()
    await session.refresh(pn)
    return pn


async def _agent(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    voice_enabled: bool = True,
    status: str = "live",
) -> uuid.UUID:
    agent = Agent(
        organization_id=org_id,
        name=f"Front desk {uuid.uuid4().hex[:6]}",
        system_prompt="Help the caller.",
        first_message="Hi.",
        ai_disclosure=False,
        ai_disclosure_line="AI for {org}.",
        voice_config={"voice_id": "v9"},
        tools=["end_call"],
        max_duration_seconds=900,
        voice_enabled=voice_enabled,
        status=status,
    )
    session.add(agent)
    await session.commit()
    return agent.id


def _template(agent_id, version=None) -> dict:
    body = call_flows.agent_flow(agent_id).model_dump(mode="json")
    body["version"] = version
    return body


def _end_flow(version=None) -> dict:
    return {
        "nodes": [{"key": "start", "kind": "start"}, {"key": "end", "kind": "end"}],
        "edges": [{"from_key": "start", "to_key": "end", "kind": "next"}],
        "version": version,
    }


def _remove_livekit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``get_livekit_optional`` return None, as on a server with no
    LiveKit settings."""
    app.dependency_overrides.pop(calls_routes.get_livekit_optional, None)
    monkeypatch.setattr(settings, "livekit_url", "")
    monkeypatch.setattr(settings, "livekit_api_key", "")
    monkeypatch.setattr(settings, "livekit_api_secret", "")


def _per_request_sessions(session_factory):
    """Give each request its own session, so two requests run in two
    transactions and the database locks are what order them."""

    async def per_request_session():
        async with session_factory() as s:
            yield s

    saved = app.dependency_overrides[get_session]
    app.dependency_overrides[get_session] = per_request_session
    return lambda: app.dependency_overrides.__setitem__(get_session, saved)


def _msgs(r: httpx.Response) -> list[str]:
    return [d["msg"] for d in r.json()["detail"]]


async def _number_row(session: AsyncSession, number_id) -> PhoneNumber:
    session.expire_all()
    return await session.get(PhoneNumber, number_id)


async def _audits(session: AsyncSession, org_id, action: str) -> list[AuditLog]:
    return list(
        (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.organization_id == org_id, AuditLog.action == action
                )
            )
        ).scalars()
    )


# ---------------------------------------------------------------------------
# GET and PUT
# ---------------------------------------------------------------------------


async def test_get_without_flow_is_404(client, org, async_session) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    r = await client.get(f"/v1/numbers/{number.id}/call-flow", headers=headers)
    assert r.status_code == 404
    r = await client.get(f"/v1/numbers/{uuid.uuid4()}/call-flow", headers=headers)
    assert r.status_code == 404


async def test_put_template_then_get(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)

    r = await client.put(
        f"/v1/numbers/{number_id}/call-flow",
        json=_template(agent),
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    inbound_hooks["attach"].assert_awaited_once()
    livekit_mock.add_inbound_number.assert_awaited_once()
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == agent
    assert row.inbound_registered_at is not None

    got = await client.get(f"/v1/numbers/{number_id}/call-flow", headers=headers)
    assert got.status_code == 200
    assert got.json() == r.json()
    assert {n["key"]: n["agent_id"] for n in got.json()["nodes"]} == {
        "start": None,
        "agent": str(agent),
    }
    # The bare path works too.
    assert (
        await client.get(f"/numbers/{number_id}/call-flow", headers=headers)
    ).status_code == 200

    logs = await _audits(async_session, org_id, "number.call_flow.update")
    assert len(logs) == 1
    assert logs[0].resource_id == number_id
    assert logs[0].payload["version"] == 1
    assert logs[0].payload["voice_agent_id"] == str(agent)


async def test_get_body_can_be_sent_back(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    url = f"/v1/numbers/{number.id}/call-flow"
    assert (
        await client.put(url, json=_template(agent), headers=headers)
    ).status_code == 200
    got = (await client.get(url, headers=headers)).json()
    assert all("needs_targets" in node for node in got["nodes"])
    r = await client.put(url, json=got, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2


@pytest.mark.parametrize(
    "where", ["flow", "node", "edge"], ids=["flow", "node", "edge"]
)
async def test_misspelled_field_is_refused(
    client, org, async_session, inbound_hooks, where
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    body = _template(agent)
    if where == "flow":
        body["show_caller_numbr"] = True
    elif where == "node":
        body["nodes"][1]["agentid"] = str(agent)
    else:
        body["edges"][0]["knd"] = "next"
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow", json=body, headers=headers
    )
    assert r.status_code == 422, r.text
    assert (
        await client.get(f"/v1/numbers/{number.id}/call-flow", headers=headers)
    ).status_code == 404


async def test_ring_put_runs_the_people_checks(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    """A person outside the workspace: the save is refused, naming the ring
    step."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    body = _ring_flow([str(uuid.uuid4())]).model_dump(mode="json")
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow", json=body, headers=headers
    )
    assert r.status_code == 422, r.text
    assert {
        "loc": ["body", "nodes", "ring", "targets"],
        "msg": FOREIGN_TARGET,
        "type": "value_error",
    } in r.json()["detail"]
    livekit_mock.add_inbound_number.assert_not_awaited()


def test_delete_declares_only_its_own_errors() -> None:
    op = app.openapi()["paths"]["/v1/numbers/{number_id}/call-flow"]["delete"]
    responses = op["responses"]
    assert responses["404"]["description"] == "The number does not exist."
    assert "rules" not in responses.get("422", {}).get("description", "")
    assert {"502", "503"} <= set(responses)


async def test_show_caller_number_default_is_true(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    body = _template(agent)
    body.pop("show_caller_number", None)
    url = f"/v1/numbers/{number.id}/call-flow"
    r = await client.put(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["show_caller_number"] is True
    body["show_caller_number"] = False
    body["version"] = 1
    r = await client.put(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert (await client.get(url, headers=headers)).json()[
        "show_caller_number"
    ] is False


async def test_recording_enabled_flow_saves(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    body = _template(agent)
    body["recording_enabled"] = True
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow", json=body, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["recording_enabled"] is True


async def test_start_end_unregisters_and_clears_agent(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    r = await client.put(
        f"/v1/numbers/{number_id}/call-flow",
        json=_template(agent),
        headers=headers,
    )
    assert r.status_code == 200, r.text

    r = await client.put(
        f"/v1/numbers/{number_id}/call-flow", json=_end_flow(1), headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    inbound_hooks["detach"].assert_awaited_once()
    livekit_mock.remove_inbound_number.assert_awaited()
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None


async def _two_people(session: AsyncSession, org_id) -> list[str]:
    ids = []
    for phone, name in ((CONTACT_PHONE, "Sam Lee"), (MEMBER_PHONE, "Kai Park")):
        contact = Contact(organization_id=org_id, name=name, phone_e164=phone)
        session.add(contact)
        await session.commit()
        await _verify(session, org_id, phone)
        ids.append(str(contact.id))
    return ids


def _forward_body(targets: list[str], **node) -> dict:
    return {
        "nodes": [
            {"key": "start", "kind": "start"},
            {"key": "ring", "kind": "ring", "ring_seconds": 20, "targets": targets}
            | node,
            {"key": "end", "kind": "end"},
        ],
        "edges": [
            {"from_key": "start", "to_key": "ring", "kind": "next"},
            {"from_key": "ring", "to_key": "end", "kind": "no_answer"},
        ],
    }


def _handover_body(agent, targets: list[str]) -> dict:
    return {
        "nodes": [
            {"key": "start", "kind": "start"},
            {"key": "desk", "kind": "agent", "agent_id": str(agent)},
            {"key": "people", "kind": "ring", "ring_seconds": 30, "targets": targets},
        ],
        "edges": [
            {"from_key": "start", "to_key": "desk", "kind": "next"},
            {"from_key": "desk", "to_key": "people", "kind": "handover"},
        ],
    }


def _ring_first_then_agent(agent, target: str) -> dict:
    return {
        "nodes": [
            {"key": "start", "kind": "start"},
            {"key": "ring", "kind": "ring", "ring_seconds": 20, "targets": [target]},
            {"key": "desk", "kind": "agent", "agent_id": str(agent)},
        ],
        "edges": [
            {"from_key": "start", "to_key": "ring", "kind": "next"},
            {"from_key": "ring", "to_key": "desk", "kind": "no_answer"},
            {"from_key": "ring", "to_key": "desk", "kind": "failed"},
        ],
    }


@pytest.mark.parametrize(
    "template", ["agent", "forward", "handover", "ring_then_agent"]
)
async def test_each_template_saves_and_registers(
    client, org, async_session, inbound_hooks, livekit_mock, template
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    people = await _two_people(async_session, org_id)
    body = {
        "agent": lambda: _template(agent),
        "forward": lambda: _forward_body(people[:1]),
        "handover": lambda: _handover_body(agent, people),
        "ring_then_agent": lambda: _ring_first_then_agent(agent, people[0]),
    }[template]()
    url = f"/v1/numbers/{number.id}/call-flow"
    r = await client.put(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    livekit_mock.add_inbound_number.assert_awaited_once()
    row = await _number_row(async_session, number.id)
    assert row.inbound_registered_at is not None
    got = (await client.get(url, headers=headers)).json()
    assert got == r.json()
    rings = [n for n in got["nodes"] if n["kind"] == "ring"]
    for ring in rings:
        assert ring["answer_check"] == "press_1"
        assert ring["needs_targets"] is False


async def test_forward_ring_with_two_targets_is_422(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    people = await _two_people(async_session, org_id)
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow",
        json=_forward_body(people),
        headers=headers,
    )
    assert r.status_code == 422, r.text
    (err,) = [
        d
        for d in r.json()["detail"]
        if d["loc"] == ["body", "nodes", "ring", "targets"]
    ]
    assert "rings one person" in err["msg"]
    # Plain words, no vendor.
    assert "Twilio" not in err["msg"] and "LiveKit" not in err["msg"]


async def test_handover_ring_with_two_targets_saves(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    people = await _two_people(async_session, org_id)
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow",
        json=_handover_body(agent, people),
        headers=headers,
    )
    assert r.status_code == 200, r.text
    (ring,) = [n for n in r.json()["nodes"] if n["kind"] == "ring"]
    assert ring["targets"] == people


def _ring_of(flow: dict) -> dict:
    (ring,) = [n for n in flow["nodes"] if n["kind"] == "ring"]
    return ring


@pytest.mark.parametrize(
    "change",
    ["check_stopped", "contact_phone", "contact_cleared", "member_phone"]
    + ["member_cleared"],
)
async def test_phone_no_longer_confirmed_skips_only_that_person(
    client, org, async_session, inbound_hooks, livekit_mock, change
) -> None:
    """However a phone stops being confirmed, the flow keeps answering and
    saving. Only that person is skipped, and they ring again once their
    phone is confirmed."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    contact = Contact(
        organization_id=org_id,
        name="Sam Lee",
        phone_e164=CONTACT_PHONE,
        email="sam@example.com",
    )
    async_session.add(contact)
    await async_session.commit()
    uid = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    await _verify(async_session, org_id, CONTACT_PHONE)
    await _verify(async_session, org_id, MEMBER_PHONE)
    contact_wire, member_wire = str(contact.id), f"member:{uid}"
    url = f"/v1/numbers/{number.id}/call-flow"
    body = _handover_body(agent, [contact_wire, member_wire])
    r = await client.put(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert _ring_of(r.json())["skipped_targets"] == []

    if change == "check_stopped":
        checks = (await client.get("/v1/phone-checks", headers=headers)).json()["items"]
        (check_id,) = [c["id"] for c in checks if c["phone_e164"] == CONTACT_PHONE]
        r = await client.delete(f"/v1/phone-checks/{check_id}", headers=headers)
    elif change.startswith("contact"):
        phone = "+14155550133" if change == "contact_phone" else None
        r = await client.patch(
            f"/v1/contacts/{contact_wire}", json={"phone_e164": phone}, headers=headers
        )
    elif change == "member_phone":
        r = await client.put(
            f"/v1/members/{uid}/phone",
            json={"phone_e164": "+14155550133"},
            headers=headers,
        )
    else:
        r = await client.delete(f"/v1/members/{uid}/phone", headers=headers)
    assert r.is_success, r.text

    gone, kept = contact_wire, member_wire
    if change.startswith("member"):
        gone, kept = kept, gone
    flow = (await client.get(url, headers=headers)).json()
    ring = _ring_of(flow)
    assert ring["targets"] == [contact_wire, member_wire]
    assert ring["skipped_targets"] == [gone]
    assert ring["needs_targets"] is False
    row = await _number_row(async_session, number.id)
    assert row.inbound_registered_at is not None

    # The flow as read saves back, and the person stays in it.
    r = await client.put(url, json=flow, headers=headers)
    assert r.status_code == 200, r.text
    assert _ring_of(r.json()) == ring
    saves = (
        await async_session.execute(
            select(AuditLog.payload).where(
                AuditLog.action == "number.call_flow.update",
                AuditLog.resource_id == number.id,
            )
        )
    ).scalars()
    assert [p["skipped_targets"] for p in saves if p["version"] == 2] == [[gone]]
    # A live call's agent offers only the person Hail can ring.
    offered = await handover_targets(
        async_session, agent, flow_targets=[contact_wire, member_wire]
    )
    assert [t["contact_id"] for t in offered] == [kept]


async def test_person_saved_unconfirmed_rings_once_confirmed(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    """A forward ring of one unconfirmed person before an agent: the flow
    saves and the agent answers. Alone, the number answers nothing until the
    phone is confirmed."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    contact = await _contact(async_session, org_id)
    wire = str(contact.id)
    url = f"/v1/numbers/{number.id}/call-flow"
    r = await client.put(url, json=_ring_first_then_agent(agent, wire), headers=headers)
    assert r.status_code == 200, r.text
    ring = _ring_of(r.json())
    assert ring["skipped_targets"] == [wire] and ring["needs_targets"] is True
    row = await _number_row(async_session, number.id)
    assert row.inbound_registered_at is not None

    r = await client.put(
        url, json=_forward_body([wire]) | {"version": 1}, headers=headers
    )
    assert r.status_code == 200, r.text
    row = await _number_row(async_session, number.id)
    assert row.inbound_registered_at is None

    await _verify(async_session, org_id, CONTACT_PHONE)
    ring = _ring_of((await client.get(url, headers=headers)).json())
    assert ring["skipped_targets"] == [] and ring["needs_targets"] is False


@pytest.mark.parametrize("change", ["confirm", "member_phone"])
async def test_phone_change_during_a_save_still_registers_the_number(
    org, async_session, session_factory, inbound_hooks, livekit_mock, change
) -> None:
    """A phone gets confirmed, or set to a confirmed one, while a flow that
    rings it is being saved: the re-check waits for the save, then registers
    the number."""
    org_id, _headers = org
    number = await _seed_number(async_session, org_id)
    uid = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    async with session_factory() as saver, session_factory() as other:
        await org_lock(saver, org_id)
        row = await saver.get(PhoneNumber, number.id)
        await call_flows.replace_flow(saver, row, _ring_flow([f"member:{uid}"]))
        await _verify(async_session, org_id, MEMBER_PHONE)
        if change == "confirm":
            check = SimpleNamespace(phone_e164=MEMBER_PHONE)
            work = phone_checks_routes._recheck_numbers_ringing(
                other, livekit_mock, org_id, check
            )
        else:
            work = contacts_routes._recheck_member_numbers(
                other, livekit_mock, org_id, uid
            )
        task = asyncio.create_task(work)
        await asyncio.sleep(0.3)
        assert not task.done()
        await saver.commit()
        await asyncio.wait_for(task, 10)
    row = await _number_row(async_session, number.id)
    assert row.inbound_registered_at is not None


async def test_a_ring_time_refusal_names_its_field(
    client, org, async_session, inbound_hooks
) -> None:
    # A rule about one field of a step names that field, so a client marks it.
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    people = await _two_people(async_session, org_id)
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow",
        json=_forward_body(people[:1], ring_seconds=None),
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert {
        "loc": ["body", "nodes", "ring", "ring_seconds"],
        "msg": "A ring step needs a ring time. Set one.",
        "type": "value_error",
    } in r.json()["detail"]


async def test_a_person_listed_twice_names_the_people_field(
    client, org, async_session, inbound_hooks
) -> None:
    # The store refuses this one, after the other checks: its 422 still
    # names the field, like every other rule about the people to ring.
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    person = (await _two_people(async_session, org_id))[0]
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow",
        json=_handover_body(agent, [person, person]),
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == [
        {
            "loc": ["body", "nodes", "people", "targets"],
            "msg": call_flows.DUPLICATE_TARGET,
            "type": "value_error",
        }
    ]


async def test_detect_is_still_not_available(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    people = await _two_people(async_session, org_id)
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow",
        json=_forward_body(people[:1], answer_check="detect"),
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert {
        "loc": ["body", "nodes", "ring", "answer_check"],
        "msg": NOT_AVAILABLE_YET,
        "type": "value_error",
    } in r.json()["detail"]


async def test_several_broken_rules_give_several_errors(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    body = {
        "nodes": [
            {"key": "start", "kind": "start"},
            # A second start: a flow-wide error.
            {"key": "start2", "kind": "start"},
            # No agent, and no way in.
            {"key": "desk", "kind": "agent"},
            {"key": "end", "kind": "end"},
        ],
        "edges": [
            {"from_key": "start", "to_key": "end", "kind": "next"},
            {"from_key": "start2", "to_key": "end", "kind": "next"},
        ],
    }
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow", json=body, headers=headers
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert len(detail) >= 3
    locs = [d["loc"] for d in detail]
    assert ["body", "nodes", "desk"] in locs
    assert ["body"] in locs
    assert all(d["type"] == "value_error" for d in detail)


async def test_version_conflicts_are_409(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    url = f"/v1/numbers/{number.id}/call-flow"
    # A version for a flow that does not exist.
    r = await client.put(url, json=_end_flow(1), headers=headers)
    assert r.status_code == 409
    assert r.json()["detail"] == FLOW_CHANGED

    assert (await client.put(url, json=_end_flow(), headers=headers)).status_code == 200
    # Create again over an existing flow.
    r = await client.put(url, json=_end_flow(), headers=headers)
    assert r.status_code == 409
    assert (
        await client.put(url, json=_end_flow(1), headers=headers)
    ).status_code == 200
    # A stale version.
    r = await client.put(url, json=_end_flow(1), headers=headers)
    assert r.status_code == 409
    assert r.json()["detail"] == FLOW_CHANGED
    assert (await client.get(url, headers=headers)).json()["version"] == 2


@pytest.mark.parametrize("existing", [True, False])
async def test_concurrent_puts_with_one_version(
    client, org, async_session, inbound_hooks, session_factory, existing
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    url = f"/v1/numbers/{number.id}/call-flow"
    version = None
    if existing:
        r = await client.put(url, json=_end_flow(), headers=headers)
        assert r.status_code == 200
        version = 1
    restore = _per_request_sessions(session_factory)
    try:
        r1, r2 = await asyncio.gather(
            client.put(url, json=_end_flow(version), headers=headers),
            client.put(url, json=_end_flow(version), headers=headers),
        )
    finally:
        restore()
    assert sorted([r1.status_code, r2.status_code]) == [200, 409], (r1.text, r2.text)
    got = await client.get(url, headers=headers)
    assert got.json()["version"] == (2 if existing else 1)


async def test_registration_failure_rolls_back(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    url = f"/v1/numbers/{number_id}/call-flow"
    assert (await client.put(url, json=_end_flow(), headers=headers)).status_code == 200
    before = (await client.get(url, headers=headers)).json()

    livekit_mock.add_inbound_number.side_effect = RuntimeError("refused")
    r = await client.put(url, json=_template(agent, 1), headers=headers)
    assert r.status_code == 502, r.text
    assert r.json()["detail"] == REGISTRATION_FAILED

    assert (await client.get(url, headers=headers)).json() == before
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None
    # Only the first save is on record.
    assert len(await _audits(async_session, org_id, "number.call_flow.update")) == 1


async def test_no_livekit_is_503_and_saves_nothing(
    client, org, async_session, inbound_hooks, monkeypatch
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id)
    _remove_livekit_settings(monkeypatch)
    url = f"/v1/numbers/{number.id}/call-flow"
    r = await client.put(url, json=_template(agent), headers=headers)
    assert r.status_code == 503, r.text
    assert (await client.get(url, headers=headers)).status_code == 404
    # Nothing to register: a start -> end flow saves without LiveKit.
    assert (await client.put(url, json=_end_flow(), headers=headers)).status_code == 200


async def test_paused_agent_saves_and_registers(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id, status="paused")
    r = await client.put(
        f"/v1/numbers/{number_id}/call-flow",
        json=_template(agent),
        headers=headers,
    )
    assert r.status_code == 200, r.text
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == agent
    assert row.inbound_registered_at is not None


async def test_agent_of_another_workspace_is_refused(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    other_org, _k, _p = await insert_org_and_key(
        async_session, org_slug="other", org_name="Other"
    )
    foreign = await _agent(async_session, other_org)
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow",
        json=_template(foreign),
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert {
        "loc": ["body", "nodes", "agent", "agent_id"],
        "msg": FOREIGN_AGENT,
        "type": "value_error",
    } in r.json()["detail"]
    inbound_hooks["attach"].assert_not_awaited()


async def test_number_of_another_workspace_is_404(
    client, org, async_session, inbound_hooks
) -> None:
    _org_id, headers = org
    other_org, _k, _p = await insert_org_and_key(
        async_session, org_slug="other", org_name="Other"
    )
    number = await _seed_number(async_session, other_org)
    url = f"/v1/numbers/{number.id}/call-flow"
    assert (await client.get(url, headers=headers)).status_code == 404
    assert (await client.put(url, json=_end_flow(), headers=headers)).status_code == 404
    assert (await client.delete(url, headers=headers)).status_code == 404


async def test_a_flow_turns_calls_on_for_its_agents(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    agent = await _agent(async_session, org_id, voice_enabled=False, status="paused")
    url = f"/v1/numbers/{number.id}/call-flow"
    r = await client.put(url, json=_template(agent), headers=headers)
    assert r.status_code == 200, r.text
    paused = {n["key"]: n["agent_paused"] for n in r.json()["nodes"]}
    assert paused["agent"] is True
    assert paused["start"] is False
    row = await async_session.get(Agent, agent, populate_existing=True)
    assert (row.voice_enabled, row.status) == (True, "paused")
    audits = (
        await async_session.execute(
            select(AuditLog.payload).where(
                AuditLog.action == "agent.update", AuditLog.resource_id == agent
            )
        )
    ).scalars()
    assert list(audits) == [{"fields": ["voice_enabled"]}]

    # What GET returns saves back as is.
    body = (await client.get(url, headers=headers)).json()
    r = await client.put(url, json=body, headers=headers)
    assert r.status_code == 200, r.text


async def test_number_without_voice_is_refused(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id, capabilities=("sms",))
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow", json=_end_flow(), headers=headers
    )
    assert r.status_code == 422, r.text
    assert {"loc": ["body"], "msg": NO_VOICE, "type": "value_error"} in r.json()[
        "detail"
    ]


async def test_released_number_is_refused(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id, state="released")
    r = await client.put(
        f"/v1/numbers/{number.id}/call-flow", json=_end_flow(), headers=headers
    )
    assert r.status_code == 422, r.text


async def test_phone_system_number_takes_only_an_agent(
    client, org, async_session, livekit_mock, monkeypatch
) -> None:
    org_id, headers = org
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())
    livekit_mock.create_pbx_inbound_trunk.return_value = "ST_in"
    livekit_mock.create_pbx_outbound_trunk.return_value = "ST_out"
    conn, _password = await create_connection(
        async_session,
        livekit_mock,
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
    url = f"/v1/numbers/{number_id}/call-flow"

    r = await client.put(url, json=_end_flow(), headers=headers)
    assert r.status_code == 422, r.text
    assert {"loc": ["body"], "msg": PBX_ONLY_AGENT, "type": "value_error"} in r.json()[
        "detail"
    ]

    r = await client.put(url, json=_template(agent), headers=headers)
    assert r.status_code == 200, r.text
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == agent
    assert row.inbound_registered_at is not None


# ---------------------------------------------------------------------------
# DELETE
# ---------------------------------------------------------------------------


async def test_delete_unregisters(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    url = f"/v1/numbers/{number_id}/call-flow"
    assert (
        await client.put(url, json=_template(agent), headers=headers)
    ).status_code == 200

    r = await client.delete(url, headers=headers)
    assert r.status_code == 204, r.text
    inbound_hooks["detach"].assert_awaited_once()
    assert (await client.get(url, headers=headers)).status_code == 404
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None
    logs = await _audits(async_session, org_id, "number.call_flow.delete")
    assert len(logs) == 1 and logs[0].resource_id == number_id

    # Again: nothing to delete, nothing written.
    assert (await client.delete(url, headers=headers)).status_code == 204
    assert len(await _audits(async_session, org_id, "number.call_flow.delete")) == 1


async def test_delete_clears_an_agent_with_no_flow_row(
    client, org, async_session, inbound_hooks, livekit_mock
) -> None:
    """A number whose agent was written without a flow row (an older API
    during a deploy) still answers calls: DELETE clears and unregisters it."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    number.voice_agent_id = await _agent(async_session, org_id)
    number.inbound_registered_at = datetime.now(timezone.utc)
    await async_session.commit()

    r = await client.delete(f"/v1/numbers/{number_id}/call-flow", headers=headers)
    assert r.status_code == 204, r.text
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None


async def test_failed_save_after_registering_undoes_the_carrier_step(
    client, org, async_session, inbound_hooks, livekit_mock, monkeypatch
) -> None:
    """The carrier step runs before the commit. When the save fails after
    it, the carrier is put back, so the number does not answer calls the
    database knows nothing about."""
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)

    async def _gone(*_args, **_kwargs):
        return None

    monkeypatch.setattr(call_flows_routes, "load_flow", _gone)
    r = await client.put(
        f"/v1/numbers/{number_id}/call-flow", json=_template(agent), headers=headers
    )
    assert r.status_code == 500, r.text
    inbound_hooks["attach"].assert_awaited_once()
    inbound_hooks["detach"].assert_awaited_once()
    livekit_mock.remove_inbound_number.assert_awaited()
    row = await _number_row(async_session, number_id)
    assert row.inbound_registered_at is None
    assert row.voice_agent_id is None


async def test_delete_failure_keeps_the_flow(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    agent = await _agent(async_session, org_id)
    url = f"/v1/numbers/{number_id}/call-flow"
    assert (
        await client.put(url, json=_template(agent), headers=headers)
    ).status_code == 200
    inbound_hooks["detach"].side_effect = RuntimeError("carrier down")
    r = await client.delete(url, headers=headers)
    assert r.status_code == 502, r.text
    assert (await client.get(url, headers=headers)).status_code == 200
    row = await _number_row(async_session, number_id)
    assert row.voice_agent_id == agent
    assert row.inbound_registered_at is not None


# ---------------------------------------------------------------------------
# check_targets: the per-person save checks, one test each (called
# directly; test_ring_put_runs_the_people_checks covers the route).
# ---------------------------------------------------------------------------


def _ring_flow(targets: list[str]) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="ring", kind="ring", ring_seconds=20, targets=targets),
        ],
        edges=[FlowEdgeIn(from_key="start", to_key="ring", kind="next")],
    )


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


async def _verify(session: AsyncSession, org_id: uuid.UUID, phone: str) -> None:
    session.add(
        PhoneCheck(
            organization_id=org_id,
            phone_e164=phone,
            method="sms",
            verified_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()


async def test_check_targets_accepts_verified_people(async_session) -> None:
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = await _contact(async_session, org_id)
    member = await seed_member(
        async_session,
        org_id,
        name="Kai Park",
        email="kai@example.com",
        phone=MEMBER_PHONE,
    )
    await _verify(async_session, org_id, CONTACT_PHONE)
    await _verify(async_session, org_id, MEMBER_PHONE)
    flow = _ring_flow([str(contact.id), f"member:{member}"])
    assert await check_targets(async_session, org_id, flow) == []


def _handover_ring_flow(targets: list[str]) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="agent", kind="agent", agent_id=uuid.uuid4()),
            FlowNodeIn(key="ring", kind="ring", ring_seconds=20, targets=targets),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="agent", kind="next"),
            FlowEdgeIn(from_key="agent", to_key="ring", kind="handover"),
        ],
    )


async def test_check_targets_forward_ring_refuses_an_extension(async_session) -> None:
    """A forward ring rings phone numbers only: an extension could forward
    the call back to the Hail number and loop."""
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = await _contact(async_session, org_id, phone=None, extension="204")
    errs = await check_targets(async_session, org_id, _ring_flow([str(contact.id)]))
    assert [e.key for e in errs] == ["ring"]
    assert errs[0].msg == (
        "Sam Lee has only an extension, and this ring step rings phone "
        "numbers. To reach an extension, let an agent hand the call over."
    )


async def test_check_targets_handover_ring_keeps_an_extension(async_session) -> None:
    """On a phone system number the agent's handover dials the extension
    inside that phone system."""
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = await _contact(async_session, org_id, phone=None, extension="204")
    flow = _handover_ring_flow([str(contact.id)])
    assert await check_targets(async_session, org_id, flow, pbx=True) == []


async def test_check_targets_carrier_handover_ring_refuses_an_extension(
    async_session,
) -> None:
    """A number that is not on a phone system cannot dial an extension."""
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = await _contact(async_session, org_id, phone=None, extension="204")
    flow = _handover_ring_flow([str(contact.id)])
    errs = await check_targets(async_session, org_id, flow, pbx=False)
    assert [e.key for e in errs] == ["ring"]
    assert errs[0].msg == (
        "Sam Lee has only an extension, and only a connected phone system can "
        "ring one. Add a phone number for Sam Lee, or choose someone else."
    )


@pytest.mark.parametrize("pbx", [False, True])
@pytest.mark.parametrize("handover", [False, True])
@pytest.mark.parametrize("state", ["no_phone", "never_checked", "stopped"])
async def test_check_targets_unconfirmed_person_passes(
    async_session, monkeypatch, state, handover, pbx
) -> None:
    """A person Hail cannot ring yet never refuses the flow, whatever else
    is true of their phone: rings skip them."""
    monkeypatch.setattr(call_flows_routes, "sells_in", lambda country: False)
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = Contact(
        organization_id=org_id,
        name="Sam Lee",
        email="sam@example.com",
        phone_e164=None if state == "no_phone" else CONTACT_PHONE,
    )
    async_session.add(contact)
    await async_session.commit()
    if state == "stopped":
        await _verify(async_session, org_id, CONTACT_PHONE)
        check = (await async_session.execute(select(PhoneCheck))).scalar_one()
        check.stopped_at = datetime.now(timezone.utc)
        await async_session.commit()
    wires = [str(contact.id)]
    flow = _handover_ring_flow(wires) if handover else _ring_flow(wires)
    assert await check_targets(async_session, org_id, flow, pbx=pbx) == []


async def test_check_targets_foreign_and_bad_ids(async_session) -> None:
    org_id, _k, _p = await insert_org_and_key(async_session)
    other, _k2, _p2 = await insert_org_and_key(
        async_session, org_slug="other", org_name="Other"
    )
    foreign = await _contact(async_session, other)
    errs = await check_targets(
        async_session, org_id, _ring_flow([str(foreign.id), "not-an-id"])
    )
    assert sorted(e.msg for e in errs) == sorted([FOREIGN_TARGET, BAD_TARGET_ID])
    assert {e.key for e in errs} == {"ring"}


async def test_check_targets_country_not_sold(async_session, monkeypatch) -> None:
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = await _contact(async_session, org_id)
    await _verify(async_session, org_id, CONTACT_PHONE)
    monkeypatch.setattr(call_flows_routes, "sells_in", lambda country: False)
    errs = await check_targets(async_session, org_id, _ring_flow([str(contact.id)]))
    assert len(errs) == 1 and "country" in errs[0].msg

    def _missing_catalog(country):
        raise FileNotFoundError("catalog")

    monkeypatch.setattr(call_flows_routes, "sells_in", _missing_catalog)
    errs = await check_targets(async_session, org_id, _ring_flow([str(contact.id)]))
    assert len(errs) == 1 and "country" in errs[0].msg


async def test_check_targets_compliance_gate(async_session, monkeypatch) -> None:
    org_id, _k, _p = await insert_org_and_key(async_session)
    contact = await _contact(async_session, org_id)
    await _verify(async_session, org_id, CONTACT_PHONE)

    async def _deny(db, organization_id, to_e164):
        return GateResult(allowed=False, reason="suppressed")

    monkeypatch.setattr(call_flows_routes, "check_handover_allowed", _deny)
    errs = await check_targets(async_session, org_id, _ring_flow([str(contact.id)]))
    assert len(errs) == 1 and "cannot be called" in errs[0].msg


async def test_check_targets_hail_number(async_session) -> None:
    org_id, _k, _p = await insert_org_and_key(async_session)
    other, _k2, _p2 = await insert_org_and_key(
        async_session, org_slug="other", org_name="Other"
    )
    await _seed_number(async_session, other, e164=CONTACT_PHONE)
    contact = await _contact(async_session, org_id)
    await _verify(async_session, org_id, CONTACT_PHONE)
    errs = await check_targets(async_session, org_id, _ring_flow([str(contact.id)]))
    assert len(errs) == 1 and "Hail number" in errs[0].msg
