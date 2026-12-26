"""The setup chosen at onboarding goes on the workspace's first new number
(hailhq.api.number_setup)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from hailhq.api import number_setup
from hailhq.api.number_orders import finish_order
from hailhq.core import call_flows
from hailhq.core.models import (
    Agent,
    AuditLog,
    CarrierVerification,
    NumberOffer,
    OnboardingSetup,
    PhoneNumber,
)
from hailhq.core.number_offers import CarrierOffer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key
from .test_call_flows_api import (  # noqa: F401 (fixture)
    _agent,
    _seed_number,
    inbound_hooks,
)


@pytest.fixture()
async def org(async_session: AsyncSession):
    org_id, _key, _plain = await insert_org_and_key(async_session)
    return org_id


async def _setup(
    session, org, *, flow_agent=None, sms_agent=None, created=None
) -> OnboardingSetup:
    row = OnboardingSetup(
        organization_id=org,
        choices={"goals": ["calls"]},
        number_flow=(
            call_flows.agent_flow(flow_agent).model_dump(
                mode="json", exclude={"version"}
            )
            if flow_agent
            else None
        ),
        number_sms_agent_id=sms_agent,
    )
    if created:
        row.created_at = created
    session.add(row)
    await session.commit()
    return row


async def _texting_agent(session, org):
    agent_id = await _agent(session, org)
    agent = await session.get(Agent, agent_id)
    agent.sms_enabled = True
    await session.commit()
    return agent_id


async def test_first_new_number_gets_the_setup(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    agent_id = await _texting_agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id, sms_agent=agent_id)
    number = await _seed_number(async_session, org)
    assert await number_setup.apply_setup(async_session, number.id, livekit_mock)
    await async_session.refresh(number)
    await async_session.refresh(setup)
    assert number.voice_agent_id == agent_id
    assert number.sms_agent_id == agent_id
    assert number.inbound_registered_at is not None
    inbound_hooks["attach"].assert_awaited_once()
    assert setup.applied_number_id == number.id
    flow = await call_flows.load_flow(async_session, number.id)
    assert flow is not None and call_flows.start_agent(flow) == agent_id
    # Once: the next number keeps no setup.
    second = await _seed_number(async_session, org, e164="+14155550101")
    assert not await number_setup.apply_setup(async_session, second.id, livekit_mock)
    assert await call_flows.load_flow(async_session, second.id) is None


async def test_number_with_its_own_flow_keeps_it(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    mine = await _agent(async_session, org)
    other = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=other)
    number = await _seed_number(async_session, org)
    await call_flows.replace_flow(async_session, number, call_flows.agent_flow(mine))
    await async_session.commit()
    # The workspace routed its first number itself: the setup retires.
    assert await number_setup.apply_setup(async_session, number.id, livekit_mock)
    await async_session.refresh(setup)
    await async_session.refresh(number)
    assert number.voice_agent_id == mine
    assert setup.applied_number_id is None
    assert setup.applied_at is not None
    # A number bought later, kept idle on purpose, is never set up.
    later = (await _seed_number(async_session, org, e164="+14155550104")).id
    await number_setup.apply_waiting_setups(livekit_mock)
    assert not await number_setup.apply_setup(async_session, later, livekit_mock)
    idle = await async_session.get(PhoneNumber, later, populate_existing=True)
    assert idle.voice_agent_id is None


async def test_number_bought_before_onboarding_is_left_alone(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    agent_id = await _agent(async_session, org)
    number = await _seed_number(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    assert not await number_setup.apply_setup(async_session, number.id, livekit_mock)


async def test_setup_whose_agent_is_gone_ends(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    # An agent of another workspace: gone from this one for good.
    other_org, _key, _plain = await insert_org_and_key(async_session)
    agent_id = await _agent(async_session, other_org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    number = await _seed_number(async_session, org)
    # Marked done, so it never blocks or runs again; the number stays as it is.
    assert await number_setup.apply_setup(async_session, number.id, livekit_mock)
    await async_session.refresh(setup)
    assert setup.applied_number_id == number.id
    assert await call_flows.load_flow(async_session, number.id) is None
    inbound_hooks["attach"].assert_not_awaited()


async def test_the_setup_turns_calls_and_texts_on(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """As connecting an agent by hand does; a paused agent stays paused."""
    agent_id = await _agent(async_session, org, voice_enabled=False, status="paused")
    agent = await async_session.get(Agent, agent_id)
    agent.sms_enabled = False
    await async_session.commit()
    await _setup(async_session, org, flow_agent=agent_id, sms_agent=agent_id)
    number = await _seed_number(async_session, org)
    assert await number_setup.apply_setup(async_session, number.id, livekit_mock)
    await async_session.refresh(number)
    assert (number.voice_agent_id, number.sms_agent_id) == (agent_id, agent_id)
    agent = await async_session.get(Agent, agent_id, populate_existing=True)
    assert (agent.voice_enabled, agent.sms_enabled) == (True, True)
    assert agent.status == "paused"
    audit = await async_session.scalar(
        select(AuditLog).where(AuditLog.resource_id == agent_id)
    )
    assert audit.payload == {"fields": ["sms_enabled", "voice_enabled"]}
    assert audit.actor_kind == "system"


async def test_logs_name_no_person_when_the_flow_does_not_fit(
    async_session,
    org,
    inbound_hooks,  # noqa: F811
    livekit_mock,
    monkeypatch,
    caplog,
) -> None:
    from hailhq.api.routes import call_flows as routes
    from hailhq.core.call_flows import FlowError

    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    number = await _seed_number(async_session, org)
    key = next(n["key"] for n in setup.number_flow["nodes"] if n["kind"] == "agent")

    async def errors(*_args):
        return [FlowError(key, "Sam Lee has no phone.")]

    monkeypatch.setattr(routes, "flow_save_errors", errors)
    with caplog.at_level("INFO", logger=number_setup.logger.name):
        await number_setup.apply_setup(async_session, number.id, livekit_mock)
    assert "agent step" in caplog.text
    assert "Sam Lee" not in caplog.text


async def test_background_pass_takes_the_oldest_number(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    older = (await _seed_number(async_session, org)).id
    await _seed_number(async_session, org, e164="+14155550101")
    await number_setup.apply_waiting_setups(livekit_mock)
    setup = await async_session.get(OnboardingSetup, org, populate_existing=True)
    assert setup.applied_number_id == older


async def test_order_that_finishes_later_gets_the_setup(
    async_session, org, inbound_hooks, livekit_mock, monkeypatch  # noqa: F811
) -> None:
    """A carrier order that was still processing when it was bought."""
    monkeypatch.setattr(
        number_setup, "get_livekit_optional", lambda: _ready(livekit_mock)
    )
    monkeypatch.setattr("hailhq.api.number_orders.notify_number_ready", lambda _n: None)
    monkeypatch.setattr(
        "hailhq.api.number_orders.notify_balance_debited", lambda _o: None
    )
    agent_id = await _agent(async_session, org)
    await _setup(async_session, org, flow_agent=agent_id)
    offer = CarrierOffer(
        provider="twilio",
        e164="+14155550100",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        monthly_cents=150,
        setup_cents=0,
        readiness="ready",
    )
    number = PhoneNumber(
        organization_id=org,
        e164=offer.e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provisioning_state="pending",
        provisioning_metadata={"offer": offer.model_dump(mode="json"), "billed": False},
    )
    async_session.add(number)
    await async_session.commit()
    await finish_order(async_session, number, resource_id="PN_test")
    assert number.provisioning_state == "active"
    assert number.voice_agent_id == agent_id
    assert number.inbound_registered_at is not None


async def _ready(value):
    return value


async def test_number_that_cannot_take_it_leaves_it_for_the_next(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """A call flow setup and a texts-only first number: the setup waits for
    a number that takes calls."""
    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    texts_only = (
        await _seed_number(
            async_session, org, capabilities=("sms",), e164="+14155550102"
        )
    ).id
    assert not await number_setup.apply_setup(async_session, texts_only, livekit_mock)
    voice = (await _seed_number(async_session, org, e164="+14155550103")).id
    await number_setup.apply_waiting_setups(livekit_mock)
    setup = await async_session.get(OnboardingSetup, org, populate_existing=True)
    assert setup.applied_number_id == voice


async def test_setup_waits_for_the_number_bought_on_approval(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """A number held for documents: one bought meanwhile in the console is
    left alone; the held one gets the setup once bought."""
    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    # Its documents are in review: the purchase can still be bought.
    async_session.add(
        CarrierVerification(
            organization_id=org,
            provider="twilio",
            country_code="GB",
            number_type="mobile",
            subject_type="person",
            purpose="number",
            state="submitted",
            provider_refs={},
            requirements_version="x",
            filed_e164="+447700900123",
            created_at=datetime.now(timezone.utc) + timedelta(seconds=5),
        )
    )
    quote = NumberOffer(
        organization_id=org,
        offer={
            "e164": "+447700900123",
            "provider": "twilio",
            "country_code": "GB",
            "number_type": "mobile",
            "capabilities": ["voice", "sms"],
        },
        expires_at=datetime.now(timezone.utc),
        buy_when_approved_at=datetime.now(timezone.utc),
        buy_subject_type="person",
        buy_agreed_cents=400,
    )
    async_session.add(quote)
    await async_session.commit()
    console = (await _seed_number(async_session, org, e164="+14155550105")).id
    assert not await number_setup.apply_setup(async_session, console, livekit_mock)
    held = (await _seed_number(async_session, org, e164="+447700900123")).id
    quote = await async_session.get(NumberOffer, quote.id)
    quote.number_id = held
    await async_session.commit()
    await number_setup.apply_waiting_setups(livekit_mock)
    setup = await async_session.get(OnboardingSetup, org, populate_existing=True)
    assert setup.applied_number_id == held


async def test_the_retries_count_from_when_the_number_turned_active(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """An order that took days: the week of retries starts at activation."""
    inbound_hooks["attach"].side_effect = RuntimeError("carrier down")
    agent_id = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id)
    number_id = (await _seed_number(async_session, org)).id
    number = await async_session.get(PhoneNumber, number_id)
    setup.created_at = datetime.now(timezone.utc) - timedelta(days=9)
    number.created_at = datetime.now(timezone.utc) - timedelta(days=8)
    number.acquired_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await async_session.commit()
    assert not await number_setup.apply_setup(async_session, number_id, livekit_mock)
    setup = await async_session.get(OnboardingSetup, org, populate_existing=True)
    assert setup.applied_at is None


async def test_the_retries_end_and_the_texts_agent_goes_on(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """Calls still not registered a week after the purchase: the call flow
    is dropped and the texts agent goes on."""
    inbound_hooks["attach"].side_effect = RuntimeError("carrier down")
    agent_id = await _agent(async_session, org)
    texts = await _agent(async_session, org)
    setup = await _setup(async_session, org, flow_agent=agent_id, sms_agent=texts)
    number_id = (await _seed_number(async_session, org)).id
    assert not await number_setup.apply_setup(async_session, number_id, livekit_mock)
    number = await async_session.get(PhoneNumber, number_id, populate_existing=True)
    setup = await async_session.get(OnboardingSetup, org, populate_existing=True)
    assert setup.applied_at is None
    setup.created_at = datetime.now(timezone.utc) - timedelta(days=9)
    number.created_at = datetime.now(timezone.utc) - timedelta(days=8)
    number.acquired_at = None
    await async_session.commit()
    assert await number_setup.apply_setup(async_session, number_id, livekit_mock)
    number = await async_session.get(PhoneNumber, number_id, populate_existing=True)
    assert number.sms_agent_id == texts
    assert await call_flows.load_flow(async_session, number_id) is None


async def test_after_the_purchase_stops_the_next_pick_gets_it(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """A number bought while the purchase waited is not the one the stop
    email asks for: the number bought after the stop gets the setup."""
    agent_id = await _agent(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) - timedelta(days=3),
    )
    async_session.add(
        CarrierVerification(
            organization_id=org,
            provider="twilio",
            country_code="GB",
            number_type="mobile",
            subject_type="person",
            purpose="number",
            state="submitted",
            provider_refs={},
            requirements_version="x",
        )
    )
    quote = NumberOffer(
        organization_id=org,
        offer={
            "e164": "+447700900123",
            "provider": "twilio",
            "country_code": "GB",
            "number_type": "mobile",
            "capabilities": ["voice", "sms"],
        },
        expires_at=datetime.now(timezone.utc),
        buy_when_approved_at=datetime.now(timezone.utc) - timedelta(days=2),
        buy_subject_type="person",
        buy_agreed_cents=400,
    )
    async_session.add(quote)
    await async_session.commit()
    meanwhile = await _seed_number(async_session, org, e164="+14155550105")
    meanwhile.created_at = datetime.now(timezone.utc) - timedelta(days=1)
    quote.buy_stopped_at = datetime.now(timezone.utc) - timedelta(hours=1)
    quote.buy_stopped_reason = "unavailable"
    await number_setup.note_purchase_ended(async_session, quote, quote.buy_stopped_at)
    await async_session.commit()
    # The stopped quote purged later: the setup still counts from the stop.
    await async_session.delete(quote)
    await async_session.commit()
    picked = (await _seed_number(async_session, org, e164="+14155550106")).id
    assert await number_setup.apply_setup(async_session, picked, livekit_mock)
    assert await call_flows.load_flow(async_session, picked) is not None


async def test_another_purchase_ending_never_moves_the_setup(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """A texts-only purchase cannot take a call flow: its stop leaves the
    number the setup already found."""
    agent_id = await _agent(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) - timedelta(days=3),
    )
    first = await _seed_number(async_session, org, e164="+14155550107")
    first.created_at = datetime.now(timezone.utc) - timedelta(days=1)
    other = NumberOffer(
        organization_id=org,
        offer={
            "e164": "+447700900124",
            "provider": "twilio",
            "country_code": "GB",
            "number_type": "mobile",
            "capabilities": ["sms"],
        },
        expires_at=datetime.now(timezone.utc),
        buy_when_approved_at=datetime.now(timezone.utc) - timedelta(days=2),
        buy_subject_type="person",
        buy_agreed_cents=400,
        buy_stopped_at=datetime.now(timezone.utc),
        buy_stopped_reason="unavailable",
    )
    async_session.add(other)
    await async_session.commit()
    await number_setup.note_purchase_ended(async_session, other, other.buy_stopped_at)
    await async_session.commit()
    assert await number_setup.apply_setup(async_session, first.id, livekit_mock)
    assert await call_flows.load_flow(async_session, first.id) is not None


async def test_an_unfiled_purchase_ending_never_moves_the_setup(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """No documents filed: the setup never waited for it, so a number bought
    meanwhile still gets the setup."""
    agent_id = await _agent(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) - timedelta(days=3),
    )
    first = await _seed_number(async_session, org, e164="+14155550108")
    first.created_at = datetime.now(timezone.utc) - timedelta(days=1)
    unfiled = NumberOffer(
        organization_id=org,
        offer={
            "e164": "+447700900125",
            "provider": "twilio",
            "country_code": "GB",
            "number_type": "mobile",
            "capabilities": ["voice"],
        },
        expires_at=datetime.now(timezone.utc),
        buy_when_approved_at=datetime.now(timezone.utc) - timedelta(days=2),
        buy_subject_type="person",
        buy_agreed_cents=400,
        buy_stopped_at=datetime.now(timezone.utc),
        buy_stopped_reason="expired",
    )
    async_session.add(unfiled)
    await async_session.commit()
    await number_setup.note_purchase_ended(
        async_session, unfiled, unfiled.buy_stopped_at
    )
    await async_session.commit()
    assert await number_setup.apply_setup(async_session, first.id, livekit_mock)
    assert await call_flows.load_flow(async_session, first.id) is not None


async def test_a_purchase_that_bought_its_number_goes_first(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """An older purchase still waits, a newer one bought its number: that
    number gets the setup now."""
    agent_id = await _agent(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) - timedelta(days=3),
    )
    async_session.add(
        CarrierVerification(
            organization_id=org,
            provider="twilio",
            country_code="GB",
            number_type="mobile",
            subject_type="person",
            purpose="number",
            state="submitted",
            provider_refs={},
            requirements_version="x",
        )
    )
    picked = {
        "e164": "+447700900126",
        "provider": "twilio",
        "country_code": "GB",
        "number_type": "mobile",
        "capabilities": ["voice"],
    }
    bought = await _seed_number(async_session, org, e164="+447700900127")
    for days, number_id in ((2, None), (1, bought.id)):
        async_session.add(
            NumberOffer(
                organization_id=org,
                offer=picked,
                expires_at=datetime.now(timezone.utc),
                buy_when_approved_at=datetime.now(timezone.utc) - timedelta(days=days),
                buy_subject_type="person",
                buy_agreed_cents=400,
                number_id=number_id,
            )
        )
    await async_session.commit()
    assert await number_setup.apply_setup(async_session, bought.id, livekit_mock)
    assert await call_flows.load_flow(async_session, bought.id) is not None


async def test_a_released_bought_number_still_waits_for_the_next_purchase(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """A purchase bought a number that is gone; another still waits: a
    number bought by hand meanwhile never takes the setup."""
    agent_id = await _agent(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) - timedelta(days=3),
    )
    async_session.add(
        CarrierVerification(
            organization_id=org,
            provider="twilio",
            country_code="GB",
            number_type="mobile",
            subject_type="person",
            purpose="number",
            state="submitted",
            provider_refs={},
            requirements_version="x",
        )
    )
    picked = {
        "e164": "+447700900126",
        "provider": "twilio",
        "country_code": "GB",
        "number_type": "mobile",
        "capabilities": ["voice"],
    }
    gone = await _seed_number(async_session, org, e164="+447700900128")
    gone.provisioning_state = "released"
    for days, number_id in ((2, gone.id), (1, None)):
        async_session.add(
            NumberOffer(
                organization_id=org,
                offer=picked,
                expires_at=datetime.now(timezone.utc),
                buy_when_approved_at=datetime.now(timezone.utc) - timedelta(days=days),
                buy_subject_type="person",
                buy_agreed_cents=400,
                number_id=number_id,
            )
        )
    await async_session.commit()
    by_hand = await _seed_number(async_session, org, e164="+14155550199")
    assert not await number_setup.apply_setup(async_session, by_hand.id, livekit_mock)
    assert await call_flows.load_flow(async_session, by_hand.id) is None


async def test_no_wait_for_a_purchase_whose_documents_were_refused(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """No verification of its kind in review or approved: nothing will be
    bought, so the next number gets the setup."""
    agent_id = await _agent(async_session, org)
    await _setup(async_session, org, flow_agent=agent_id)
    async_session.add(
        NumberOffer(
            organization_id=org,
            offer={
                "e164": "+447700900123",
                "provider": "twilio",
                "country_code": "GB",
                "number_type": "mobile",
            },
            expires_at=datetime.now(timezone.utc),
            buy_when_approved_at=datetime.now(timezone.utc),
            buy_subject_type="person",
            buy_agreed_cents=400,
        )
    )
    await async_session.commit()
    ready = (await _seed_number(async_session, org, e164="+14155550107")).id
    assert await number_setup.apply_setup(async_session, ready, livekit_mock)


async def test_a_picked_number_bought_by_hand_gets_the_setup(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """The workspace bought the held number itself: Hail stops as owned, and
    that number gets the setup."""
    agent_id = await _agent(async_session, org)
    await _setup(
        async_session,
        org,
        flow_agent=agent_id,
        created=datetime.now(timezone.utc) - timedelta(days=3),
    )
    own = (await _seed_number(async_session, org, e164="+14155550108")).id
    async_session.add(
        NumberOffer(
            organization_id=org,
            offer={"e164": "+14155550108"},
            expires_at=datetime.now(timezone.utc),
            buy_when_approved_at=datetime.now(timezone.utc) - timedelta(days=2),
            buy_subject_type="person",
            buy_agreed_cents=400,
            buy_stopped_at=datetime.now(timezone.utc),
            buy_stopped_reason="owned",
        )
    )
    await async_session.commit()
    assert await number_setup.apply_setup(async_session, own, livekit_mock)


async def test_no_wait_for_a_purchase_that_cannot_take_the_setup(
    async_session, org, inbound_hooks, livekit_mock  # noqa: F811
) -> None:
    """A held SMS-only number never holds back a call flow."""
    agent_id = await _agent(async_session, org)
    await _setup(async_session, org, flow_agent=agent_id)
    async_session.add(
        CarrierVerification(
            organization_id=org,
            provider="twilio",
            country_code="GB",
            number_type="mobile",
            subject_type="person",
            purpose="number",
            state="submitted",
            provider_refs={},
            requirements_version="x",
        )
    )
    async_session.add(
        NumberOffer(
            organization_id=org,
            offer={
                "e164": "+447700900124",
                "provider": "twilio",
                "country_code": "GB",
                "number_type": "mobile",
                "capabilities": ["sms"],
            },
            expires_at=datetime.now(timezone.utc),
            buy_when_approved_at=datetime.now(timezone.utc),
            buy_subject_type="person",
            buy_agreed_cents=400,
        )
    )
    await async_session.commit()
    voice = (await _seed_number(async_session, org, e164="+14155550109")).id
    assert await number_setup.apply_setup(async_session, voice, livekit_mock)
