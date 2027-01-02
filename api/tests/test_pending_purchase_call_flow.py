"""The call flow of a purchase on approval (``call_flow``) goes on the number
once it is bought (hailhq.api.number_setup)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.api import number_setup
from hailhq.api.number_orders import purge_expired_quotes
from hailhq.api.routes import call_flows as flow_routes
from hailhq.core import call_flows
from hailhq.core.models import (
    Agent,
    AuditLog,
    Contact,
    NumberOffer,
    OnboardingSetup,
    OrgClosure,
    PhoneNumber,
)
from hailhq.core.testing.fixtures import seed_member
from sqlalchemy import select, text

from .conftest import insert_org_and_key
from .test_call_flows_api import (  # noqa: F401 (fixture)
    CONTACT_PHONE,
    _agent,
    _contact,
    _end_flow,
    _forward_body,
    _handover_body,
    _ring_first_then_agent,
    _seed_number,
    _template,
    _two_people,
    _verify,
    inbound_hooks,
)
from .test_onboarding_number_setup import _setup
from .test_pending_purchase_agent import (
    URL,
    _ask,
    _bought,
    _fails,
    _pass_reads,
    _read,
)
from .test_pending_purchases import (  # noqa: F401 (fixtures)
    OTHER,
    PICKED,
    _approved_with_hold,
    _carrier,
    _offer,
    _quote,
    no_wait_for_papers,
    pending_purchases,
    quiet,
)
from .test_verifications_api import _auth, pinned_catalog  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def calls_reach_every_country(monkeypatch) -> None:
    """The pinned catalog lists no country of the people here."""
    monkeypatch.setattr(flow_routes, "sells_in", lambda _country: True)


async def _change(client, key, purchase_id, status=200, **body) -> dict:
    resp = await client.patch(f"{URL}/{purchase_id}", json=body, headers=_auth(key))
    assert resp.status_code == status, resp.text
    return resp.json()


async def _listed(client, key) -> list[dict]:
    return (await client.get(URL, headers=_auth(key))).json()["items"]


async def _saved(session, quote_id, agent_id, flow) -> None:
    """The purchase on ``quote_id`` names this agent and this call flow."""
    row = await _read(session, NumberOffer, quote_id)
    number_setup.name_answer(row, {"connect_agent_id": agent_id, "call_flow": flow})
    await session.commit()


async def _flow_bought(session, org, flow, agent_id=None, **kwargs):
    number_id, quote_id = await _bought(session, org, None, **kwargs)
    await _saved(session, quote_id, agent_id, flow)
    return number_id, quote_id


def _shape(flow) -> tuple:
    """What a flow does: its steps, with who answers or rings, and arrows."""
    flow = flow if isinstance(flow, dict) else flow.model_dump(mode="json")
    return (
        {
            (n["key"], n["kind"], n.get("agent_id"), tuple(n.get("targets") or ()))
            for n in flow["nodes"]
        },
        {(e["from_key"], e["to_key"], e["kind"]) for e in flow["edges"]},
    )


# ---------------------------------------------------------------------------
# Asking and changing


async def test_asking_and_changing_save_what_is_sent(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id = str(await _agent(async_session, org))
    [person, _] = await _two_people(async_session, org)
    phone, both = _forward_body([person]), _ring_first_then_agent(agent_id, person)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    made = await _ask(client, key, quote_id, call_flow={**phone, "version": 7})
    assert (made["connect_agent_id"], made["call_flow"]["version"]) == (None, None)
    assert _shape(made["call_flow"]) == _shape(phone)

    async def owes():
        return (await _read(async_session, NumberOffer, quote_id)).buy_agent_owes

    assert await owes() == ["voice"]
    # Left out: the saved one stays, from a new quote and in a change.
    newer = await _quote(async_session, org, _offer(PICKED))
    again = await _ask(client, key, newer, connect_agent_id=agent_id)
    assert (again["id"], again["connect_agent_id"]) == (made["id"], agent_id)
    assert _shape(again["call_flow"]) == _shape(phone)
    assert await owes() == ["voice", "sms"]
    changed = await _change(client, key, quote_id, call_flow=both)
    assert changed["connect_agent_id"] == agent_id
    assert _shape(changed["call_flow"]) == _shape(both)
    assert (await _change(client, key, quote_id)) == changed
    [listed] = await _listed(client, key)
    assert listed == changed
    # What is shown can be sent back.
    assert (
        await _change(client, key, quote_id, call_flow=changed["call_flow"])
    ) == changed
    # Null removes only the one it is sent for.
    gone = await _change(client, key, quote_id, connect_agent_id=None)
    assert gone["connect_agent_id"] is None and gone["call_flow"] is not None
    assert await owes() == ["voice"]
    await _change(client, key, quote_id, connect_agent_id=agent_id)
    gone = await _change(client, key, quote_id, call_flow=None)
    assert (gone["connect_agent_id"], gone["call_flow"]) == (agent_id, None)
    assert await owes() == ["voice", "sms"]
    gone = await _change(client, key, quote_id, connect_agent_id=None, call_flow=None)
    assert (gone["connect_agent_id"], gone["call_flow"]) == (None, None)
    assert await owes() is None
    audits = await async_session.scalars(
        select(AuditLog).where(AuditLog.action == "number.pending_purchase.update")
    )
    assert audits.all()[-1].payload["fields"] == ["call_flow", "connect_agent_id"]


async def test_the_shown_flow_is_one_a_number_takes(
    client, async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    made = await _ask(
        client, key, quote_id, call_flow=_ring_first_then_agent(agent_id, person)
    )
    number = await _seed_number(async_session, org, e164=OTHER)
    resp = await client.put(
        f"/numbers/{number.id}/call-flow", json=made["call_flow"], headers=_auth(key)
    )
    assert resp.status_code == 200, resp.text


async def test_a_number_without_calls_takes_no_call_flow(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    [person, _] = await _two_people(async_session, org)
    texts_only = _offer(PICKED).model_copy(update={"capabilities": ["sms"]})
    quote_id = await _quote(async_session, org, texts_only)
    body = {"quote_id": str(quote_id), "subject_type": "person"}
    resp = await client.post(
        URL, json={**body, "call_flow": _forward_body([person])}, headers=_auth(key)
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "call_flow"]
    asked = await _ask(client, key, quote_id)
    assert asked["capabilities"] == ["sms"]
    refused = await _change(
        client, key, quote_id, 422, call_flow=_forward_body([person])
    )
    assert refused["detail"][0]["loc"] == ["body", "call_flow"]


async def test_an_unconfirmed_phone_and_a_paused_agent_are_shown_not_refused(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    paused = await _agent(async_session, org, status="paused")
    person = str((await _contact(async_session, org)).id)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    made = await _ask(
        client, key, quote_id, call_flow=_ring_first_then_agent(paused, person)
    )

    def steps(purchase):
        return {n["key"]: n for n in purchase["call_flow"]["nodes"]}

    ring = steps(made)["ring"]
    assert (ring["skipped_targets"], ring["needs_targets"]) == ([person], True)
    assert steps(made)["desk"]["agent_paused"]
    await _verify(async_session, org, CONTACT_PHONE)
    [listed] = await _listed(client, key)
    ring = steps(listed)["ring"]
    assert (ring["skipped_targets"], ring["needs_targets"]) == ([], False)


@pytest.mark.parametrize("how", ["post", "patch"])
async def test_a_refused_flow_names_its_field_and_saves_nothing(
    client, async_session, how
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    other_org, _, _ = await insert_org_and_key(async_session)
    mine = await _agent(async_session, org)
    foreign = await _agent(async_session, other_org)
    people = await _two_people(async_session, org)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    if how == "patch":
        await _ask(client, key, quote_id)
    flow = ["body", "call_flow"]
    cases = [
        (_template(foreign), [*flow, "nodes", "agent", "agent_id"]),
        (_forward_body([str(uuid.uuid4())]), [*flow, "nodes", "ring", "targets"]),
        (_forward_body(["nobody"]), [*flow, "nodes", "ring", "targets"]),
        (_forward_body(people), [*flow, "nodes", "ring", "targets"]),
        (
            _forward_body(people[:1], ring_seconds=5),
            [*flow, "nodes", "ring", "ring_seconds"],
        ),
        # Found only when a flow is written on a number.
        (
            _handover_body(mine, [people[0], people[0]]),
            [*flow, "nodes", "people", "targets"],
        ),
        ({"nodes": [], "edges": []}, flow),
    ]
    for body, loc in cases:
        if how == "post":
            got = await _ask(client, key, quote_id, status=422, call_flow=body)
        else:
            got = await _change(client, key, quote_id, status=422, call_flow=body)
        assert loc in [e["loc"] for e in got["detail"]], got
    got = await _change(
        client,
        key,
        quote_id,
        422 if how == "patch" else 404,
        connect_agent_id=str(foreign),
    )
    if how == "patch":
        assert got["detail"][0]["loc"] == ["body", "connect_agent_id"]
        assert (await _listed(client, key))[0]["call_flow"] is None
    else:
        assert await _listed(client, key) == []


async def test_a_change_never_starts_a_purchase(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    _, _, other_key = await insert_org_and_key(async_session)
    agent_id = str(await _agent(async_session, org))
    quote_id = await _quote(async_session, org, _offer(PICKED))
    # A quote nobody asked to buy, an unknown one, another workspace's.
    await _change(client, key, quote_id, 404, connect_agent_id=agent_id)
    await _change(client, key, uuid.uuid4(), 404, connect_agent_id=agent_id)
    await _ask(client, key, quote_id)
    await _change(client, other_key, quote_id, 404, connect_agent_id=None)

    async def stands():
        row = await _read(async_session, NumberOffer, quote_id)
        return row.buy_when_approved_at, row.expires_at, row.buy_stopped_at

    before = await stands()
    await _change(client, key, quote_id, connect_agent_id=agent_id)
    assert await stands() == before
    await pending_purchases._stop(async_session, quote_id, org, "unavailable")
    before = await stands()
    await _change(client, key, quote_id, 404, connect_agent_id=agent_id)
    assert await stands() == before and before[2] is not None
    # Stopped by an order whose result is unknown: its number id is kept.
    row = await _read(async_session, NumberOffer, quote_id)
    row.number_id = uuid.uuid4()
    await async_session.commit()
    await _change(client, key, quote_id, 404, connect_agent_id=agent_id)
    row.buy_stopped_at = row.buy_stopped_reason = None
    await async_session.commit()
    await _change(client, key, quote_id, 409, connect_agent_id=agent_id)


async def test_a_stop_forgets_the_flow_and_another_buyer_keeps_it(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    [person, _] = await _two_people(async_session, org)
    flow = _forward_body([person])
    offer = _offer(PICKED)
    offer.subject_types = ["person", "business"]
    quote_id = await _quote(async_session, org, offer)
    await _ask(client, key, quote_id, call_flow=flow)
    made = await _ask(client, key, quote_id, subject_type="business")
    assert made["subject_type"] == "business"
    assert _shape(made["call_flow"]) == _shape(flow)
    await pending_purchases._stop(async_session, quote_id, org, "unavailable")
    made = await _ask(client, key, quote_id)
    assert (made["state"], made["call_flow"]) == ("waiting", None)
    await _change(client, key, quote_id, call_flow=flow)
    resp = await client.delete(f"{URL}/{quote_id}", headers=_auth(key))
    assert resp.status_code == 204, resp.text
    assert (await _ask(client, key, quote_id))["call_flow"] is None
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_call_flow, row.buy_agent_owes) == (None, None)


# ---------------------------------------------------------------------------
# On the bought number


@pytest.mark.parametrize("bought", [PICKED, OTHER])
@pytest.mark.parametrize("choice", ["agent", "phone_then_agent", "phone", "later"])
async def test_each_choice_works_once_the_number_is_bought(
    client,
    async_session,
    monkeypatch,
    quiet,  # noqa: F811
    inbound_hooks,  # noqa: F811
    livekit_mock,
    choice,
    bought,
) -> None:
    """Also on the closest number, when the picked one is gone."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    agent_id = await _agent(async_session, org, voice_enabled=False)
    (await async_session.get(Agent, agent_id)).sms_enabled = False
    [person, _] = await _two_people(async_session, org)
    ask = {
        "agent": {"connect_agent_id": str(agent_id)},
        "phone_then_agent": {
            "connect_agent_id": str(agent_id),
            "call_flow": _ring_first_then_agent(agent_id, person),
        },
        "phone": {"call_flow": _forward_body([person])},
        "later": {},
    }[choice]
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _ask(client, key, quote_id, **ask)
    _, approval = await _approved_with_hold(async_session, org, 250)
    _carrier(monkeypatch, [_offer(bought, ready=True, approvals=[approval])])

    async def lk():
        return livekit_mock

    monkeypatch.setattr(number_setup, "get_livekit_optional", lk)
    await pending_purchases.buy_one(async_session, quote_id)
    row = await _read(async_session, NumberOffer, quote_id)
    number = await _read(async_session, PhoneNumber, row.number_id)
    assert number.e164 == bought
    with_agent = choice in ("agent", "phone_then_agent")
    assert number.sms_agent_id == (agent_id if with_agent else None)
    assert number.voice_agent_id == (agent_id if choice == "agent" else None)
    assert (number.inbound_registered_at is None) == (choice == "later")
    flow = await call_flows.load_flow(async_session, number.id)
    if "call_flow" in ask:
        assert _shape(flow) == _shape(ask["call_flow"])
    else:
        assert (flow is None) == (choice == "later")
    agent = await _read(async_session, Agent, agent_id)
    assert (agent.voice_enabled, agent.sms_enabled) == (with_agent, with_agent)
    [listed] = await _listed(client, key)
    assert listed["state"] == "bought"
    assert (listed["connect_agent_id"], listed["call_flow"]) == (None, None)


async def test_a_failed_registration_is_tried_again(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    [person, _] = await _two_people(async_session, org)
    flow = _forward_body([person])
    number_id, quote_id = await _flow_bought(async_session, org, flow)
    _fails(monkeypatch)
    await number_setup.apply_waiting_setups(livekit_mock)
    assert await call_flows.load_flow(async_session, number_id) is None
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_call_flow, row.buy_agent_owes) == (flow, ["voice"])
    # Its quote is kept while calls are owed.
    row.expires_at = datetime.now(timezone.utc) - timedelta(days=60)
    await async_session.commit()
    await purge_expired_quotes()
    _fails(monkeypatch, on=False)
    await number_setup.apply_waiting_setups(livekit_mock)
    assert _shape(await call_flows.load_flow(async_session, number_id)) == _shape(flow)
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_call_flow, row.buy_agent_owes) == (None, [])
    # Done: a flow deleted later never comes back.
    number = await _read(async_session, PhoneNumber, number_id)
    await call_flows.delete_flow(async_session, number)
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    assert await call_flows.load_flow(async_session, number_id) is None


async def test_the_tries_end_after_a_week(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    number_id, quote_id = await _flow_bought(
        async_session, org, _forward_body([person]), agent_id, days=8
    )
    _fails(monkeypatch)
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (None, agent_id)
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_call_flow, row.buy_connect_agent_id) == (None, None)


async def test_a_flow_the_number_refuses_is_not_tried_again(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    [person, _] = await _two_people(async_session, org)
    number_id, quote_id = await _flow_bought(
        async_session, org, _forward_body([person])
    )

    async def refuses(*_args):
        raise call_flows.FlowSaveError("ring", "refused", "targets")

    monkeypatch.setattr(number_setup, "replace_flow", refuses)
    await number_setup.apply_waiting_setups(livekit_mock)
    assert await call_flows.load_flow(async_session, number_id) is None
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_agent_owes, row.buy_call_flow) == ([], None)


@pytest.mark.parametrize(
    ("caps", "calls", "texts"),
    [(("voice",), True, False), (("sms",), False, True)],
)
async def test_a_number_with_one_channel_takes_its_part(
    async_session, inbound_hooks, livekit_mock, caps, calls, texts  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    number_id, quote_id = await _flow_bought(
        async_session, org, _forward_body([person]), agent_id
    )
    (await _read(async_session, PhoneNumber, number_id)).capabilities = list(caps)
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    flow = await call_flows.load_flow(async_session, number_id)
    assert (flow is not None, number.sms_agent_id is not None) == (calls, texts)
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_agent_owes, row.buy_call_flow) == ([], None)


# Who left, and what a call then does: the step the start leads to.
@pytest.mark.parametrize(
    ("gone", "first"), [("person", "desk"), ("agent", "ring"), ("both", None)]
)
async def test_who_left_meanwhile_is_left_out(
    client, async_session, inbound_hooks, livekit_mock, gone, first  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    person = await _contact(async_session, org)
    await _verify(async_session, org, CONTACT_PHONE)
    flow = _ring_first_then_agent(agent_id, str(person.id))
    waiting = await _quote(async_session, org, _offer(OTHER))
    await _ask(client, key, waiting, call_flow=flow)
    number_id, quote_id = await _flow_bought(async_session, org, flow, agent_id)
    if gone != "agent":
        resp = await client.delete(f"/contacts/{person.id}", headers=_auth(key))
        assert resp.status_code == 204, resp.text
    if gone != "person":
        resp = await client.delete(f"/agents/{agent_id}", headers=_auth(key))
        assert resp.status_code == 204, resp.text
    shown = next(p for p in await _listed(client, key) if p["id"] == str(waiting))
    await number_setup.apply_waiting_setups(livekit_mock)
    saved = await call_flows.load_flow(async_session, number_id)
    if first is None:
        assert (shown["call_flow"], saved) == (None, None)
    else:
        assert _shape(shown["call_flow"]) == _shape(saved)
        assert [e.to_key for e in saved.edges] == [first]
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.inbound_registered_at is None) == (first is None)
    assert number.sms_agent_id == (agent_id if gone == "person" else None)
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_agent_owes, row.buy_call_flow) == ([], None)


@pytest.mark.parametrize("named", [True, False])
async def test_the_named_agent_takes_the_calls_of_a_flow_with_nobody_left(
    async_session, inbound_hooks, livekit_mock, named  # noqa: F811
) -> None:
    """The flow reads as none by then. With no agent named, nobody answers."""
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org) if named else None
    user_id = await seed_member(
        async_session, org, name="Sam Lee", email="sam@example.com", phone=CONTACT_PHONE
    )
    number_id, _ = await _flow_bought(
        async_session, org, _forward_body([f"member:{user_id}"]), agent_id
    )
    await async_session.execute(
        text("DELETE FROM members WHERE user_id = :user"), {"user": user_id}
    )
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (agent_id, agent_id)
    flow = await call_flows.load_flow(async_session, number_id)
    assert (flow is not None) is named


async def test_a_phone_changed_since_keeps_the_flow(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """As on a number that has the flow already: the ring skips them."""
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    flow = _ring_first_then_agent(agent_id, person)
    number_id, _ = await _flow_bought(async_session, org, flow)
    hail = (await _seed_number(async_session, org, e164=OTHER)).e164
    (await async_session.get(Contact, uuid.UUID(person))).phone_e164 = hail
    await async_session.commit()
    await _verify(async_session, org, hail)
    await number_setup.apply_waiting_setups(livekit_mock)
    assert _shape(await call_flows.load_flow(async_session, number_id)) == _shape(flow)


async def test_a_paused_agent_stays_in_the_flow(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org, voice_enabled=False, status="paused")
    number_id, _ = await _flow_bought(async_session, org, _template(agent_id))
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (agent_id, None)
    agent = await _read(async_session, Agent, agent_id)
    assert (agent.voice_enabled, agent.status) == (True, "paused")


async def test_a_flow_with_no_answer_step_goes_on_as_saved(
    client, async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(OTHER))
    made = await _ask(client, key, quote_id, call_flow=_end_flow())
    assert _shape(made["call_flow"]) == _shape(_end_flow())
    number_id, _ = await _flow_bought(async_session, org, _end_flow())
    await number_setup.apply_waiting_setups(livekit_mock)
    saved = await call_flows.load_flow(async_session, number_id)
    assert _shape(saved) == _shape(_end_flow())


# ---------------------------------------------------------------------------
# The workspace acts first


# What the workspace does while calls wait for a retry, and whether the
# purchase's flow and texts agent still go on the number.
@pytest.mark.parametrize(
    ("how", "calls", "texts"),
    [
        ("save_flow", False, True),
        ("delete_flow", False, True),
        ("patch_calls", False, True),
        ("patch_texts", True, False),
    ],
)
async def test_routing_by_hand_ends_only_that_channel(
    client,
    async_session,
    monkeypatch,
    inbound_hooks,  # noqa: F811
    livekit_mock,
    how,
    calls,
    texts,
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id, mine = await _agent(async_session, org), await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    flow = _forward_body([person])
    number_id, _ = await _flow_bought(async_session, org, flow, agent_id)
    url = f"/numbers/{number_id}"
    if how == "save_flow":
        resp = await client.put(
            f"{url}/call-flow", json=_template(mine), headers=_auth(key)
        )
    elif how == "delete_flow":
        resp = await client.delete(f"{url}/call-flow", headers=_auth(key))
    else:
        field = "voice_agent_id" if how == "patch_calls" else "sms_agent_id"
        resp = await client.patch(url, json={field: None}, headers=_auth(key))
    assert resp.status_code in (200, 204), resp.text
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    saved = await call_flows.load_flow(async_session, number_id)
    assert (saved is not None and _shape(saved) == _shape(flow)) == calls
    assert number.voice_agent_id == (mine if how == "save_flow" else None)
    assert number.sms_agent_id == (agent_id if texts else None)


async def test_the_workspace_buys_the_picked_number_itself(
    client, async_session, quiet, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    [person, _] = await _two_people(async_session, org)
    flow = _forward_body([person])
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _ask(client, key, quote_id, call_flow=flow)
    number_id = (await _seed_number(async_session, org, e164=PICKED)).id
    await number_setup.connect_named_agent(async_session, number_id, livekit_mock)
    assert _shape(await call_flows.load_flow(async_session, number_id)) == _shape(flow)
    [listed] = await _listed(client, key)
    assert (listed["state"], listed["number_id"]) == ("bought", str(number_id))


@pytest.mark.parametrize("why", ["released", "closed"])
async def test_a_number_that_is_gone_ends_it(
    async_session, inbound_hooks, livekit_mock, why  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    [person, _] = await _two_people(async_session, org)
    state = "released" if why == "released" else "active"
    number_id, quote_id = await _flow_bought(
        async_session, org, _forward_body([person]), state=state
    )
    if why == "closed":
        async_session.add(
            OrgClosure(
                organization_id=org, closed_at=datetime.now(timezone.utc), source="test"
            )
        )
        await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    assert await call_flows.load_flow(async_session, number_id) is None
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_agent_owes, row.buy_call_flow) == ([], None)


# ---------------------------------------------------------------------------
# The onboarding setup


async def test_the_onboarding_setup_never_goes_on_its_number(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    chosen = await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    setup = await _setup(async_session, org, flow_agent=chosen, sms_agent=chosen)
    number_id, _ = await _flow_bought(async_session, org, _forward_body([person]))
    _fails(monkeypatch)
    setup = await _pass_reads(async_session, setup, livekit_mock)
    assert setup.applied_at is None
    _fails(monkeypatch, on=False)
    for _ in range(2):
        setup = await _pass_reads(async_session, setup, livekit_mock)
        number = await _read(async_session, PhoneNumber, number_id)
        assert (number.voice_agent_id, number.sms_agent_id) == (None, None)
        assert setup.applied_at is None
    own = (await _seed_number(async_session, org, e164=OTHER)).id
    setup = await _pass_reads(async_session, setup, livekit_mock)
    assert setup.applied_number_id == own


@pytest.mark.parametrize("how", ["post", "patch"])
async def test_saving_a_flow_takes_the_purchase_out_of_the_setup(
    client, async_session, how
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    [person, _] = await _two_people(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    await _approved_with_hold(async_session, org, 250)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    await _ask(client, key, quote_id)
    assert setup.number_not_before is None
    flow = _forward_body([person])
    if how == "post":
        await _ask(client, key, quote_id, call_flow=flow)
    else:
        await _change(client, key, quote_id, call_flow=flow)
    setup = await _read(async_session, OnboardingSetup, org)
    assert setup.number_not_before is not None


async def test_a_deleted_agent_and_no_flow_to_remove_stay_outside_the_setup(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    await _ask(client, key, quote_id, connect_agent_id=str(agent_id))
    await async_session.delete(await _read(async_session, Agent, agent_id))
    await async_session.commit()
    await _change(client, key, quote_id, call_flow=None)
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_agent_owes == ["voice", "sms"]


async def test_a_setup_keeps_who_is_left_in_its_flow(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    setup.number_flow = _ring_first_then_agent(agent_id, str(uuid.uuid4()))
    await async_session.commit()
    number_id = (await _seed_number(async_session, org)).id
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert number.voice_agent_id == agent_id
