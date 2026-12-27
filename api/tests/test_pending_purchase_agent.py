"""The agent a purchase on approval names (``connect_agent_id``) answers the
number once it is bought (hailhq.api.number_setup)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hailhq.api import number_orders, number_setup
from hailhq.api.number_orders import finish_order, purge_expired_quotes
from hailhq.api.routes import numbers as numbers_routes
from hailhq.core import call_flows
from hailhq.core.inbound_routing import InboundRoutingError
from hailhq.core.models import (
    Agent,
    AuditLog,
    NumberOffer,
    OnboardingSetup,
    OrgClosure,
    PhoneNumber,
)
from hailhq.core.verification_hold import open_hold_cents
from sqlalchemy import select

from .conftest import insert_org_and_key
from .test_call_flows_api import (  # noqa: F401 (fixture)
    _agent,
    _seed_number,
    inbound_hooks,
)
from .test_onboarding_number_setup import _setup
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

URL = "/numbers/pending-purchases"


async def _ask(client, key, quote_id, status=201, **extra) -> dict:
    resp = await client.post(
        URL,
        json={"quote_id": str(quote_id), "subject_type": "person", **extra},
        headers=_auth(key),
    )
    assert resp.status_code == status, resp.text
    return resp.json()


async def _bought(session, org, agent_id, *, state="active", days=0, e164=PICKED):
    """A number bought on approval, whose purchase names ``agent_id``."""
    number = await _seed_number(session, org, e164=e164)
    number.provisioning_state = state
    number.acquired_at = datetime.now(timezone.utc) - timedelta(days=days)
    quote_id = await _quote(session, org, _offer(e164))
    row = await session.get(NumberOffer, quote_id)
    row.buy_when_approved_at = datetime.now(timezone.utc)
    row.buy_subject_type = "person"
    row.buy_agreed_cents = 250
    row.buy_connect_agent_id = agent_id
    row.buy_names_agent = agent_id is not None
    row.number_id = number.id
    await session.commit()
    return number.id, quote_id


async def _read(session, model, pk):
    return await session.get(model, pk, populate_existing=True)


def _fails(monkeypatch, on=True):
    async def refresh(*_args):
        raise InboundRoutingError("livekit_add", RuntimeError("down"))

    real = call_flows.refresh_registration
    monkeypatch.setattr(number_setup, "refresh_registration", refresh if on else real)


async def test_asking_saves_changes_and_clears_the_agent(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    first, second = await _agent(async_session, org), await _agent(async_session, org)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    made = await _ask(client, key, quote_id, connect_agent_id=str(first))
    assert made["connect_agent_id"] == str(first)
    # Left out: the saved one stays, also from a new quote of the number.
    again = await _ask(client, key, await _quote(async_session, org, _offer(PICKED)))
    assert (again["id"], again["connect_agent_id"]) == (made["id"], str(first))
    again = await _ask(client, key, quote_id)
    assert again["connect_agent_id"] == str(first)
    # Another one replaces it, from either quote.
    newer = await _quote(async_session, org, _offer(PICKED))
    again = await _ask(client, key, newer, connect_agent_id=str(second))
    assert (again["id"], again["connect_agent_id"]) == (made["id"], str(second))
    again = await _ask(client, key, quote_id, connect_agent_id=str(first))
    assert again["connect_agent_id"] == str(first)
    again = await _ask(client, key, quote_id, connect_agent_id=None)
    assert again["connect_agent_id"] is None
    await _ask(client, key, quote_id, connect_agent_id=str(second))
    listed = (await client.get(URL, headers=_auth(key))).json()["items"]
    assert [p["connect_agent_id"] for p in listed] == [str(second)]
    # A cancel forgets it: the next ask starts with none.
    assert (
        await client.delete(f"{URL}/{made['id']}", headers=_auth(key))
    ).status_code == 204
    assert (await _ask(client, key, quote_id))["connect_agent_id"] is None


async def test_an_agent_of_no_or_another_workspace_is_refused(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    other_org, _, _ = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    for agent_id in (await _agent(async_session, other_org), uuid.uuid4()):
        body = await _ask(
            client, key, quote_id, status=422, connect_agent_id=str(agent_id)
        )
        assert body["detail"][0]["loc"] == ["body", "connect_agent_id"]
    # Refused before anything was saved.
    assert (await client.get(URL, headers=_auth(key))).json()["items"] == []


async def test_the_bought_number_is_answered_by_the_agent(
    client,
    async_session,
    monkeypatch,
    quiet,  # noqa: F811
    inbound_hooks,  # noqa: F811
    livekit_mock,
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    agent_id = await _agent(async_session, org, voice_enabled=False)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _ask(client, key, quote_id, connect_agent_id=str(agent_id))
    vid, approval = await _approved_with_hold(async_session, org, 250)
    purchase = _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])

    async def lk():
        return livekit_mock

    monkeypatch.setattr(number_setup, "get_livekit_optional", lk)
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    row = await _read(async_session, NumberOffer, quote_id)
    number = await _read(async_session, PhoneNumber, row.number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (agent_id, agent_id)
    assert number.inbound_registered_at is not None
    assert row.buy_connect_agent_id is None
    agent = await _read(async_session, Agent, agent_id)
    assert (agent.voice_enabled, agent.sms_enabled) == (True, True)
    audit = await async_session.scalar(
        select(AuditLog).where(AuditLog.resource_id == agent_id)
    )
    assert audit.actor_kind == "system"
    assert await open_hold_cents(async_session, org, vid) == 0


async def test_an_order_that_finishes_later_connects_it(
    async_session, monkeypatch, quiet, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    number_id, _ = await _bought(async_session, org, agent_id, state="pending")
    number = await async_session.get(PhoneNumber, number_id)
    number.provisioning_metadata = {
        "billed": False,
        "offer": _offer(PICKED).model_dump(mode="json"),
    }
    await async_session.commit()
    # Still on its way: nothing yet.
    await number_setup.apply_waiting_setups(livekit_mock)
    assert (await _read(async_session, PhoneNumber, number_id)).voice_agent_id is None

    async def lk():
        return livekit_mock

    monkeypatch.setattr(number_setup, "get_livekit_optional", lk)
    monkeypatch.setattr(number_orders.sms_setup, "ensure_sms", AsyncMock())
    await finish_order(
        async_session,
        await _read(async_session, PhoneNumber, number_id),
        resource_id="PN1",
    )
    assert (
        await _read(async_session, PhoneNumber, number_id)
    ).voice_agent_id == agent_id


async def test_a_failed_connection_is_tried_again(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    number_id, quote_id = await _bought(async_session, org, agent_id)
    _fails(monkeypatch)
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    row = await _read(async_session, NumberOffer, quote_id)
    assert number.provisioning_state == "active"
    assert (number.voice_agent_id, number.sms_agent_id) == (None, None)
    assert row.buy_connect_agent_id == agent_id
    # Its quote is kept while the agent still has to be connected.
    row.expires_at = datetime.now(timezone.utc) - timedelta(days=60)
    await async_session.commit()
    await purge_expired_quotes()
    _fails(monkeypatch, on=False)
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (agent_id, agent_id)
    assert (await _read(async_session, NumberOffer, quote_id)).number_id == number_id
    # Done: an agent taken off the number later never comes back.
    number.sms_agent_id = None
    await call_flows.delete_flow(async_session, number)
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    assert (await _read(async_session, PhoneNumber, number_id)).voice_agent_id is None


async def test_after_a_week_only_texts_are_connected(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    number_id, quote_id = await _bought(async_session, org, agent_id, days=8)
    _fails(monkeypatch)
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (None, agent_id)
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_connect_agent_id is None


async def test_a_deleted_agent_leaves_the_purchase_as_it_is(
    client, async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    quote_id = await _quote(async_session, org, _offer(OTHER))
    await _ask(client, key, quote_id, connect_agent_id=str(agent_id))
    number_id, _ = await _bought(async_session, org, agent_id)
    await async_session.delete(await _read(async_session, Agent, agent_id))
    await async_session.commit()
    listed = (await client.get(URL, headers=_auth(key))).json()["items"]
    assert [(p["state"], p["connect_agent_id"]) for p in listed] == [
        ("waiting", None),
        ("bought", None),
    ]
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.provisioning_state, number.voice_agent_id) == ("active", None)


async def test_a_number_routed_by_hand_keeps_its_agent(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    mine, named = await _agent(async_session, org), await _agent(async_session, org)
    number_id, quote_id = await _bought(async_session, org, named)
    number = await _read(async_session, PhoneNumber, number_id)
    number.sms_agent_id = mine
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (None, mine)
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_connect_agent_id is None


@pytest.mark.parametrize("state", ["released", "failed"])
async def test_a_number_that_is_gone_ends_it(
    async_session, inbound_hooks, livekit_mock, state  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    _, quote_id = await _bought(async_session, org, agent_id, state=state)
    await number_setup.apply_waiting_setups(livekit_mock)
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_connect_agent_id is None


async def test_a_closed_workspace_ends_it(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    number_id, quote_id = await _bought(
        async_session, org, await _agent(async_session, org)
    )
    async_session.add(
        OrgClosure(
            organization_id=org, closed_at=datetime.now(timezone.utc), source="test"
        )
    )
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    assert (await _read(async_session, PhoneNumber, number_id)).voice_agent_id is None
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_connect_agent_id is None


async def _pass_reads(session, setup, livekit) -> OnboardingSetup:
    await number_setup.apply_waiting_setups(livekit)
    return await _read(session, OnboardingSetup, setup.organization_id)


async def test_the_onboarding_setup_never_goes_on_its_number(
    async_session, monkeypatch, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    chosen, named = await _agent(async_session, org), await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=chosen)
    number_id, quote_id = await _bought(async_session, org, named)
    # Neither while the agent waits for a retry, nor once it is connected.
    _fails(monkeypatch)
    setup = await _pass_reads(async_session, setup, livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, setup.applied_at) == (None, None)
    _fails(monkeypatch, on=False)
    for _ in range(2):
        setup = await _pass_reads(async_session, setup, livekit_mock)
        number = await _read(async_session, PhoneNumber, number_id)
        assert (number.voice_agent_id, number.sms_agent_id) == (named, named)
        assert setup.applied_at is None
    # Not after its agent is deleted, its quote is old, or it has no agents.
    row = await _read(async_session, NumberOffer, quote_id)
    row.expires_at = datetime.now(timezone.utc) - timedelta(days=60)
    number.sms_agent_id = None
    await call_flows.delete_flow(async_session, number)
    await async_session.delete(await _read(async_session, Agent, named))
    await async_session.commit()
    await purge_expired_quotes()
    setup = await _pass_reads(async_session, setup, livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, setup.applied_at) == (None, None)
    # The next number of its own gets it, and the quote can go.
    own = (await _seed_number(async_session, org, e164=OTHER)).id
    setup = await _pass_reads(async_session, setup, livekit_mock)
    assert setup.applied_number_id == own
    assert (await _read(async_session, PhoneNumber, own)).voice_agent_id == chosen
    await purge_expired_quotes()
    assert await _read(async_session, NumberOffer, quote_id) is None


async def test_a_setup_that_no_longer_fits_never_uses_up_the_number(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    other_org, _, _ = await insert_org_and_key(async_session)
    named = await _agent(async_session, org)
    # The flow's agent is not in the workspace any more.
    setup = await _setup(
        async_session, org, flow_agent=await _agent(async_session, other_org)
    )
    number_id, _ = await _bought(async_session, org, named)
    setup = await _pass_reads(async_session, setup, livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, number.sms_agent_id) == (named, named)
    assert setup.applied_at is None


async def test_a_purchase_whose_agent_is_gone_stays_outside_the_setup(
    async_session, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    org, _, _ = await insert_org_and_key(async_session)
    chosen, named = await _agent(async_session, org), await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=chosen)
    number_id, _ = await _bought(async_session, org, named)
    await async_session.delete(await _read(async_session, Agent, named))
    await async_session.commit()
    setup = await _pass_reads(async_session, setup, livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert (number.voice_agent_id, setup.applied_at) == (None, None)


async def test_approved_before_the_number_of_onboarding(
    client,
    async_session,
    monkeypatch,
    quiet,  # noqa: F811
    inbound_hooks,  # noqa: F811
    livekit_mock,
) -> None:
    """A is onboarding's purchase, B names an agent and is bought first. A
    is refused once and waits again: the setup still goes on A only."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    chosen, named = await _agent(async_session, org), await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=chosen, sms_agent=chosen)
    a = await _quote(async_session, org, _offer(OTHER), expired=True)
    await _ask(client, key, a)
    b = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _ask(client, key, b, connect_agent_id=str(named))
    _, approval = await _approved_with_hold(async_session, org, 250)
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])

    async def lk():
        return livekit_mock

    monkeypatch.setattr(number_setup, "get_livekit_optional", lk)
    await pending_purchases.buy_one(async_session, b)
    b_number = (await _read(async_session, NumberOffer, b)).number_id
    number = await _read(async_session, PhoneNumber, b_number)
    assert (number.voice_agent_id, number.sms_agent_id) == (named, named)
    setup = await _pass_reads(async_session, setup, livekit_mock)
    # B's end moved nothing: the setup did not wait for it.
    assert (setup.applied_at, setup.number_not_before) == (None, None)

    # A's order is refused at the carrier: it goes back to waiting.
    failed = await _seed_number(async_session, org, e164=OTHER)
    failed.provisioning_state = "failed"
    row = await _read(async_session, NumberOffer, a)
    row.number_id = failed.id
    await async_session.commit()
    await number_orders._end_pending_order(
        async_session, failed, _offer(OTHER), nothing_ordered=True
    )
    await async_session.commit()
    assert (await _read(async_session, NumberOffer, a)).number_id is None
    setup = await _pass_reads(async_session, setup, livekit_mock)
    assert setup.applied_at is None

    a_number = (await _seed_number(async_session, org, e164="+447700900003")).id
    row = await _read(async_session, NumberOffer, a)
    row.number_id = a_number
    await async_session.commit()
    setup = await _pass_reads(async_session, setup, livekit_mock)
    assert setup.applied_number_id == a_number
    number = await _read(async_session, PhoneNumber, a_number)
    assert (number.voice_agent_id, number.sms_agent_id) == (chosen, chosen)
    number = await _read(async_session, PhoneNumber, b_number)
    assert (number.voice_agent_id, number.sms_agent_id) == (named, named)


async def test_naming_an_agent_takes_the_purchase_out_of_the_setup(
    client, async_session
) -> None:
    """The setup waited for this purchase: as when one ends, it counts
    numbers from then on. A purchase named from the start moves nothing."""
    org, _, key = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    await _approved_with_hold(async_session, org, 250)
    quote_id = await _quote(async_session, org, _offer(OTHER))
    await _ask(client, key, quote_id, connect_agent_id=str(agent_id))
    await _ask(client, key, quote_id, connect_agent_id=str(agent_id))
    setup = await _read(async_session, OnboardingSetup, org)
    assert setup.number_not_before is None
    quote_id = await _quote(async_session, org, _offer(PICKED))
    await _ask(client, key, quote_id)
    assert setup.number_not_before is None
    await _ask(client, key, quote_id, connect_agent_id=str(agent_id))
    setup = await _read(async_session, OnboardingSetup, org)
    assert setup.number_not_before is not None


@pytest.mark.parametrize("how", ["patch", "patch_texts", "delete_flow", "save_flow"])
async def test_routing_by_hand_ends_a_waiting_agent(
    client, async_session, monkeypatch, inbound_hooks, livekit_mock, how  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    agent_id, mine = await _agent(async_session, org), await _agent(async_session, org)
    number_id, quote_id = await _bought(async_session, org, agent_id)
    _fails(monkeypatch)
    await number_setup.apply_waiting_setups(livekit_mock)
    _fails(monkeypatch, on=False)
    url = f"/numbers/{number_id}"
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_connect_agent_id == agent_id
    if how == "patch":
        body = {"voice_agent_id": None, "sms_agent_id": None}
        resp = await client.patch(url, json=body, headers=_auth(key))
    elif how == "patch_texts":
        resp = await client.patch(url, json={"sms_agent_id": None}, headers=_auth(key))
    elif how == "delete_flow":
        resp = await client.delete(f"{url}/call-flow", headers=_auth(key))
    else:
        flow = call_flows.agent_flow(mine).model_dump(mode="json", exclude={"version"})
        resp = await client.put(f"{url}/call-flow", json=flow, headers=_auth(key))
    assert resp.status_code in (200, 204), resp.text
    row = await _read(async_session, NumberOffer, quote_id)
    assert (row.buy_connect_agent_id, row.buy_names_agent) == (None, True)
    await number_setup.apply_waiting_setups(livekit_mock)
    number = await _read(async_session, PhoneNumber, number_id)
    assert number.voice_agent_id == (mine if how == "save_flow" else None)
    assert number.sms_agent_id is None


async def test_a_release_ends_a_waiting_agent(
    client, async_session, monkeypatch, inbound_hooks  # noqa: F811
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    number_id, quote_id = await _bought(
        async_session, org, await _agent(async_session, org)
    )
    released = AsyncMock()
    monkeypatch.setattr(
        numbers_routes, "carrier", lambda _name: SimpleNamespace(release=released)
    )
    resp = await client.delete(f"/numbers/{number_id}", headers=_auth(key))
    assert resp.status_code in (200, 204), resp.text
    released.assert_awaited_once()
    row = await _read(async_session, NumberOffer, quote_id)
    assert row.buy_connect_agent_id is None
