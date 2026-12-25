"""Subscription plans: the funds gate, the call cap and number purchases
count the plan month (hailhq.core.plans)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from hailhq.api.number_orders import finish_order
from hailhq.core import call_flows, inbound_calls
from hailhq.core.billing import (
    CALL_META_DOCUMENTS,
    CALL_META_PLAN_ONLY,
    get_balance_cents,
    has_funds,
    monthly_fee_ref,
)
from hailhq.core.call_allowance import (
    fees_from_plan,
    hold_parts,
    plan_minutes_left,
    plan_split,
)
from hailhq.core.carrier_offer import Approval
from hailhq.core.config import settings
from hailhq.core.db import org_lock
from hailhq.core.internal_webhook import CallQuote
from hailhq.core.models import (
    AccountCredit,
    Agent,
    Call,
    CallBalanceHold,
    CarrierVerification,
    Contact,
    NumberOffer,
    OrganizationCallSettings,
    OrganizationKnowledge,
    OrganizationPlan,
    PhoneNumber,
    PlanAllowance,
)
from hailhq.core.number_offers import CarrierOffer
from hailhq.core.plans import (
    OVER_PLAN_REF_SUFFIX,
    PLAN_NUMBER_SOURCE,
    current_allowance,
    plan_allows,
    plan_number_cents,
)
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn
from hailhq.core.verification_hold import PLAN_PART
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .conftest import insert_org_and_key
from .test_call_balance_cap import _handover, _hold
from .test_verifications_api import (  # noqa: F401 (autouse fixture)
    _approved,
    pinned_catalog,
)

SECRET = "test-internal-secret"
INBOUND_DIALED = "+14155550177"
ABROAD = "+2348100000000"


async def _plan(
    s,
    org,
    *,
    tier="pro",
    status="active",
    minutes=600,
    used=0,
    texts=10,
    emails=10,
    numbers=2,
    cap=200,
    countries=("US",),
) -> PlanAllowance:
    now = datetime.now(timezone.utc)
    plan = OrganizationPlan(
        organization_id=org,
        tier=tier,
        step_hours=10,
        billing_interval="month",
        status=status,
        stripe_customer_id="cus_test",
        stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
        started_at=now - timedelta(days=3),
        current_period_end=now + timedelta(days=27),
    )
    s.add(plan)
    await s.flush()
    row = PlanAllowance(
        organization_id=org,
        plan_id=plan.id,
        period_start=now - timedelta(days=3),
        period_end=now + timedelta(days=27),
        included_minutes=Decimal(minutes),
        used_minutes=Decimal(used),
        included_texts=texts,
        included_emails=emails,
        included_numbers=numbers,
        text_countries=list(countries),
        number_fee_cap_cents=Decimal(cap),
    )
    s.add(row)
    await s.commit()
    return row


@pytest.fixture()
def billing_on(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")


# ---------------------------------------------------------------------------
# Funds gate


async def test_plan_minutes_pass_the_gate_with_an_empty_wallet(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    assert not await has_funds(async_session, org, "call")
    await _plan(async_session, org)
    assert await has_funds(async_session, org, "call")
    assert await has_funds(async_session, org, "email")
    # Balance-only checks (purchases) ignore the plan.
    assert not await has_funds(async_session, org)


async def test_plan_texts_count_only_for_its_countries(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, countries=("US",))
    assert await has_funds(async_session, org, "text", country="US")
    assert not await has_funds(async_session, org, "text", country="DE")
    assert not await has_funds(async_session, org, "text")


async def test_used_up_or_unpaid_plan_fails_the_gate(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, minutes=60, used=60, texts=0, emails=0)
    assert not await has_funds(async_session, org, "call")
    assert not await has_funds(async_session, org, "text", country="US")
    assert not await has_funds(async_session, org, "email")
    other, _, _ = await insert_org_and_key(
        async_session, org_slug="b", initial_credit_cents=0
    )
    await _plan(async_session, other, status="past_due")
    assert not await has_funds(async_session, other, "call")
    assert await current_allowance(async_session, other) is None


async def test_month_past_the_paid_period_does_not_count(async_session):
    """A plan month that starts at or after the plan's current period end
    is not spent from, even when it covers now."""
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    row = await _plan(async_session, org)
    plan = await async_session.get(OrganizationPlan, row.plan_id)
    plan.current_period_end = row.period_start
    await async_session.commit()
    assert await current_allowance(async_session, org) is None
    assert not await has_funds(async_session, org, "call")
    assert await plan_minutes_left(async_session, org) == 0


# ---------------------------------------------------------------------------
# Schema


async def test_one_open_plan_per_workspace(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org)
    with pytest.raises(IntegrityError):
        await _plan(async_session, org)
    await async_session.rollback()


async def test_plan_ledger_row_moves_no_money(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    async_session.add(
        AccountCredit(
            organization_id=org,
            kind="plan",
            channel="voice",
            amount_cents=0,
            plan_units=Decimal("12.000"),
            ref="plan:test",
            source="plan",
        )
    )
    await async_session.commit()
    assert await get_balance_cents(async_session, org) == 500
    async_session.add(
        AccountCredit(
            organization_id=org,
            kind="plan",
            channel="voice",
            amount_cents=-5,
            plan_units=Decimal(1),
            ref="plan:bad",
            source="plan",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()


# ---------------------------------------------------------------------------
# Feature gate


async def test_plan_allows_by_tier(async_session, billing_on):
    pro, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    biz, _, _ = await insert_org_and_key(
        async_session, org_slug="b", initial_credit_cents=0
    )
    none, _, _ = await insert_org_and_key(
        async_session, org_slug="c", initial_credit_cents=0
    )
    await _plan(async_session, pro, tier="pro")
    await _plan(async_session, biz, tier="business")
    assert await plan_allows(async_session, pro, "porting")
    assert not await plan_allows(async_session, pro, "connected_phone_systems")
    assert await plan_allows(async_session, biz, "connected_phone_systems")
    assert not await plan_allows(async_session, none, "porting")


async def test_self_host_allows_every_feature(async_session, monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", "")
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    assert await plan_allows(async_session, org, "connected_phone_systems")


# ---------------------------------------------------------------------------
# Call cap


def test_plan_split():
    standard = CallQuote(Decimal(10), Decimal(0), Decimal(1), Decimal(10))
    # No plan minutes: the balance alone, as before.
    assert plan_split(Decimal(100), Decimal(0), standard, Decimal(0)) == (10, 0)
    # 30 plan minutes and an empty wallet.
    assert plan_split(Decimal(0), Decimal(30), standard, Decimal(0)) == (30, 30)
    # Then the balance: 30 + 5 minutes at 10¢.
    assert plan_split(Decimal(50), Decimal(30), standard, Decimal(0)) == (35, 30)
    # Plus minutes use 2 plan minutes each.
    plus = CallQuote(Decimal(20), Decimal(0), Decimal(2), Decimal(20))
    assert plan_split(Decimal(0), Decimal(31), plus, Decimal(0)) == (15, 15)
    # Recording (1¢) is paid from credits: an empty wallet gets nothing.
    recorded = CallQuote(Decimal(11), Decimal(0), Decimal(1), Decimal(10))
    assert plan_split(Decimal(0), Decimal(30), recorded, Decimal(0)) == (0, 0)
    assert plan_split(Decimal(5), Decimal(30), recorded, Decimal(0)) == (5, 5)
    # A quote without plan fields ignores the plan.
    old = CallQuote(Decimal(10), Decimal(0))
    assert plan_split(Decimal(0), Decimal(30), old, Decimal(0)) == (0, 0)
    assert hold_parts(recorded, Decimal(0), 6, 5) == (Decimal(16), Decimal(5))


def test_fees_from_plan():
    # A 300¢ per-call fee the plan pays with 40 plan minutes.
    fee = [(Decimal(300), Decimal(40))]
    # Enough plan minutes: the plan pays the fee and 60 minutes are left.
    assert fees_from_plan(Decimal(100), fee) == (Decimal(300), Decimal(60), Decimal(40))
    # Too few plan minutes: the balance pays the fee, as before.
    assert fees_from_plan(Decimal(30), fee) == (Decimal(0), Decimal(30), Decimal(0))
    # No plan share for the fee: the balance pays it.
    assert fees_from_plan(Decimal(100), [(Decimal(300), Decimal(0))]) == (
        Decimal(0),
        Decimal(100),
        Decimal(0),
    )
    # A handover: the call's fee, then each earlier dial's, while minutes last.
    fees = fee + [(Decimal(150), Decimal(20))] * 2
    assert fees_from_plan(Decimal(70), fees) == (Decimal(450), Decimal(10), Decimal(60))
    # The rest of the minutes then run on the plan with an empty wallet.
    quote = CallQuote(Decimal(10), Decimal(300), Decimal(1), Decimal(10), Decimal(40))
    assert plan_split(Decimal(0), Decimal(60), quote, Decimal(0)) == (60, 60)


@pytest.fixture()
def quote(monkeypatch):
    class Quote:
        price: CallQuote | None = CallQuote(
            Decimal(10), Decimal(0), Decimal(1), Decimal(10)
        )

    async def fake(org, legs, **_):
        return Quote.price

    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr("hailhq.api.routes.calls.quote_call_price", fake)
    monkeypatch.setattr("hailhq.api.routes.calls.quotes_enabled", lambda: True)
    return Quote


async def _call(client, key):
    return await client.post(
        "/calls",
        json={"to": ABROAD, "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {key}"},
    )


async def test_call_runs_on_plan_minutes(
    client, async_session, livekit_mock, add_phone_number, quote
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    async_session.add(
        OrganizationCallSettings(organization_id=org, max_duration_seconds=3600)
    )
    await async_session.commit()
    await add_phone_number(async_session, org)
    # No plan: refused, as before.
    assert (await _call(client, key)).status_code == 402
    await _plan(async_session, org, minutes=12)
    r = await _call(client, key)
    assert r.status_code == 201, r.text
    call_id = uuid.UUID(r.json()["id"])
    async_session.expire_all()
    call = await async_session.get(Call, call_id)
    assert call.max_duration_seconds == 12 * 60 - 10
    hold = await async_session.get(CallBalanceHold, call_id)
    assert hold.cents == 0
    assert hold.plan_minutes == 12
    # The live call holds every plan minute: the next call is refused.
    assert await plan_minutes_left(async_session, org) == 0
    assert (await _call(client, key)).status_code == 402


async def test_plan_pays_a_per_call_fee_with_an_empty_wallet(
    client, async_session, livekit_mock, add_phone_number, quote
):
    # A premium number: 300¢ a call, which 40 plan minutes pay.
    quote.price = CallQuote(
        Decimal(10), Decimal(300), Decimal(1), Decimal(10), Decimal(40)
    )
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    async_session.add(
        OrganizationCallSettings(organization_id=org, max_duration_seconds=3600)
    )
    await async_session.commit()
    await add_phone_number(async_session, org)
    await _plan(async_session, org, minutes=52)
    r = await _call(client, key)
    assert r.status_code == 201, r.text
    call_id = uuid.UUID(r.json()["id"])
    async_session.expire_all()
    call = await async_session.get(Call, call_id)
    # 40 plan minutes pay the fee, 12 pay the call minutes.
    assert call.max_duration_seconds == 12 * 60 - 10
    hold = await async_session.get(CallBalanceHold, call_id)
    assert hold.cents == 0
    assert hold.plan_minutes == 52


async def test_quote_without_plan_fields_is_todays_cap(
    client, async_session, livekit_mock, add_phone_number, quote
):
    quote.price = CallQuote(Decimal(40), Decimal(0))
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=500)
    async_session.add(
        OrganizationCallSettings(organization_id=org, max_duration_seconds=3600)
    )
    await async_session.commit()
    await add_phone_number(async_session, org)
    await _plan(async_session, org, minutes=600)
    r = await _call(client, key)
    assert r.status_code == 201, r.text
    call_id = uuid.UUID(r.json()["id"])
    async_session.expire_all()
    call = await async_session.get(Call, call_id)
    # $5 at 40¢: 12 minutes, the plan unused.
    assert call.max_duration_seconds == 710
    hold = await async_session.get(CallBalanceHold, call_id)
    assert hold.plan_minutes == 0


async def test_unpriced_call_needs_credits(
    client, async_session, livekit_mock, add_phone_number, quote
):
    # With no price, plan minutes cannot be set aside: only credits pay.
    quote.price = None
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await add_phone_number(async_session, org)
    await _plan(async_session, org, minutes=600)
    assert (await _call(client, key)).status_code == 402
    async_session.add(
        AccountCredit(
            organization_id=org,
            kind="credit",
            channel="credit",
            amount_cents=500,
            source="test",
            ref="top-up",
        )
    )
    await async_session.commit()
    r = await _call(client, key)
    assert r.status_code == 201, r.text
    async_session.expire_all()
    assert await async_session.get(CallBalanceHold, uuid.UUID(r.json()["id"])) is None


async def test_unpriced_handover_needs_credits(
    client, async_session, add_phone_number, monkeypatch
):
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_tw")
    monkeypatch.setattr(
        "hailhq.core.call_allowance.quote_call_price",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("hailhq.api.routes.internal.agent.quotes_enabled", lambda: True)
    org = uuid.uuid4()
    await _plan(async_session, org, minutes=600)
    data, _ = await _handover(
        client, async_session, add_phone_number, 0, timedelta(seconds=30), org=org
    )
    assert data["ok"] is False


async def test_handover_fees_come_from_the_plan_with_an_empty_wallet(
    client, async_session, add_phone_number, monkeypatch
):
    # Each line: 10¢ a minute (1 plan minute) and a 300¢ fee (40 plan minutes).
    alone = CallQuote(Decimal(10), Decimal(300), Decimal(1), Decimal(10), Decimal(40))
    both = CallQuote(Decimal(20), Decimal(600), Decimal(2), Decimal(20), Decimal(80))

    async def fake(org, legs, **_):
        return both if len(legs) == 2 else alone

    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_tw")
    monkeypatch.setattr("hailhq.core.call_allowance.quote_call_price", fake)
    # The pinned test catalog does not sell the contact's country.
    monkeypatch.setattr("hailhq.core.handover.sells_in", lambda c: True)
    monkeypatch.setattr("hailhq.api.routes.internal.agent.quotes_enabled", lambda: True)
    org = uuid.uuid4()
    await _plan(async_session, org, minutes=600)
    data, call = await _handover(
        client, async_session, add_phone_number, 0, timedelta(seconds=90), org=org
    )
    assert data["ok"] is True, data
    hold = await _hold(async_session, call.id)
    # No credits: the plan pays both fees (80 plan minutes) and the minutes.
    assert hold.cents == 0
    assert hold.plan_minutes >= 80


# ---------------------------------------------------------------------------
# Inbound calls the plan pays for


@pytest.fixture()
def inbound(monkeypatch):
    """Inbound calls on the Twilio trunk, priced at ``inbound.price``."""

    class Inbound:
        price: CallQuote | None = CallQuote(
            Decimal(10), Decimal(0), Decimal(1), Decimal(10)
        )
        quotes = 0
        documents: bool | None = None

    async def fake(org, legs, documents=False):
        Inbound.quotes += 1
        Inbound.documents = documents
        return Inbound.price

    async def no_name(_org):
        return None

    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 3600)
    monkeypatch.setattr(inbound_calls, "quote_call_price", fake)
    monkeypatch.setattr(inbound_calls, "quotes_enabled", lambda: True)
    monkeypatch.setattr(inbound_calls, "fetch_organization_name", no_name)
    return Inbound


async def _inbound_org(s, credits=0):
    org = uuid.uuid4()
    if credits:
        s.add(
            AccountCredit(
                organization_id=org,
                kind="credit",
                channel="credit",
                amount_cents=credits,
                source="test",
                ref="test",
            )
        )
    agent = Agent(
        organization_id=org,
        name="Front desk",
        system_prompt="Help.",
        voice_config={},
        tools=["end_call"],
        max_duration_seconds=3600,
    )
    s.add(agent)
    await s.flush()
    s.add(
        PhoneNumber(
            organization_id=org,
            e164=INBOUND_DIALED,
            country_code="US",
            number_type="local",
            provider="twilio",
            provisioning_state="active",
            voice_agent_id=agent.id,
        )
    )
    await s.commit()
    return org


async def _ring(s, n=1):
    return await inbound_calls.open_inbound_call(
        s,
        inbound_calls.SipAttributes(
            dialed=INBOUND_DIALED,
            caller="+14155550123",
            trunk_id="ST_in_tw",
            room_name=f"hail-in-{n}",
            provider_call_sid=f"sip-call-{n}",
        ),
    )


async def test_inbound_call_on_plan_minutes_is_capped_and_held(async_session, inbound):
    org = await _inbound_org(async_session)
    await _plan(async_session, org, minutes=12)
    first = await _ring(async_session, 1)
    assert isinstance(first, inbound_calls.Accepted)
    assert first.metadata["max_duration_seconds"] == 12 * 60 - 10
    hold = await async_session.get(CallBalanceHold, first.metadata["call_id"])
    assert (hold.cents, hold.plan_minutes) == (Decimal(0), Decimal(12))
    # Marked, so a later agent step keeps the limit the hold was sized for.
    call = await async_session.get(Call, first.metadata["call_id"])
    assert call.metadata_[CALL_META_PLAN_ONLY] is True
    # The first call holds every plan minute: a second caller is refused.
    second = await _ring(async_session, 2)
    assert isinstance(second, inbound_calls.Rejected)
    assert second.reason == "insufficient_funds"


async def test_inbound_call_on_documents_is_held_and_flagged(async_session, inbound):
    org = await _inbound_org(async_session)
    await _plan(async_session, org, minutes=12)
    agent = await async_session.scalar(
        select(Agent).where(Agent.organization_id == org)
    )
    agent.knowledge = True
    async_session.add(OrganizationKnowledge(organization_id=org))
    await async_session.commit()
    first = await _ring(async_session, 1)
    assert isinstance(first, inbound_calls.Accepted)
    assert inbound.documents is True
    call = await async_session.get(Call, first.metadata["call_id"])
    assert call.metadata_[CALL_META_DOCUMENTS] is True


async def test_ring_first_call_is_held_for_a_later_agent_on_documents(
    async_session, inbound
):
    """The hold is made before any agent answers: it is priced for the
    documents agent the flow may reach, but the call is flagged only when
    that agent takes it (start_agent_step)."""
    org = await _inbound_org(async_session)
    await _plan(async_session, org, minutes=12)
    agent = await async_session.scalar(
        select(Agent).where(Agent.organization_id == org)
    )
    agent.knowledge = True
    async_session.add(OrganizationKnowledge(organization_id=org))
    person = Contact(organization_id=org, name="Kai Park", phone_e164="+14155550161")
    async_session.add(person)
    number = await async_session.scalar(
        select(PhoneNumber).where(PhoneNumber.organization_id == org)
    )
    await async_session.commit()
    await call_flows.replace_flow(
        async_session,
        number,
        FlowIn(
            nodes=[
                FlowNodeIn(key="start", kind="start"),
                FlowNodeIn(
                    key="ring",
                    kind="ring",
                    ring_seconds=25,
                    answer_check="press_1",
                    targets=[str(person.id)],
                ),
                FlowNodeIn(key="desk", kind="agent", agent_id=agent.id),
            ],
            edges=[
                FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
                FlowEdgeIn(from_key="ring", to_key="desk", kind="no_answer"),
            ],
        ),
    )
    await async_session.commit()
    first = await _ring(async_session, 1)
    assert isinstance(first, inbound_calls.Accepted)
    assert inbound.documents is True
    call = await async_session.get(Call, first.metadata["call_id"])
    assert CALL_META_DOCUMENTS not in call.metadata_


async def test_unpriced_inbound_call_needs_credits(async_session, inbound):
    inbound.price = None
    org = await _inbound_org(async_session)
    await _plan(async_session, org, minutes=600)
    outcome = await _ring(async_session)
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "insufficient_funds"


async def test_inbound_call_with_credits_is_not_priced(async_session, inbound):
    org = await _inbound_org(async_session, credits=500)
    await _plan(async_session, org, minutes=600)
    outcome = await _ring(async_session)
    assert isinstance(outcome, inbound_calls.Accepted)
    assert inbound.quotes == 0
    assert outcome.metadata["max_duration_seconds"] == 3600
    assert await async_session.get(CallBalanceHold, outcome.metadata["call_id"]) is None
    call = await async_session.get(Call, outcome.metadata["call_id"])
    assert CALL_META_PLAN_ONLY not in call.metadata_


# ---------------------------------------------------------------------------
# Number purchases


async def _buy(client, session, monkeypatch, org, key, *, monthly):
    offer = CarrierOffer(
        provider="twilio",
        e164="+447700900001",
        country_code="GB",
        number_type="mobile",
        capabilities=["voice", "sms"],
        monthly_cents=monthly,
        setup_cents=0,
        readiness="ready",
    )
    quote = NumberOffer(
        organization_id=org,
        offer=offer.model_dump(mode="json"),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    session.add(quote)
    await session.commit()
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.purchase_ordered_number",
        AsyncMock(return_value="PN_us_1"),
    )
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    return await client.post(
        "/numbers",
        json={"country_code": "GB", "quote_id": str(quote.id)},
        headers={"Authorization": f"Bearer {key}"},
    )


async def _fee_ref(session, org, number_id):
    """The month's fee ref for the month the number was bought in."""
    number = await session.get(PhoneNumber, number_id)
    return monthly_fee_ref(org, number_id, number.acquired_at)


async def _rows(session, org):
    session.expire_all()
    return {
        r.ref: r
        for r in (
            await session.execute(
                select(AccountCredit).where(AccountCredit.organization_id == org)
            )
        ).scalars()
    }


async def test_included_number_first_month_is_paid_by_the_plan(
    client, async_session, monkeypatch
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, numbers=1, cap=200)
    r = await _buy(client, async_session, monkeypatch, org, key, monthly=115)
    assert r.status_code == 201, r.text
    number_id = uuid.UUID(r.json()["id"])
    rows = await _rows(async_session, org)
    fee = await _fee_ref(async_session, org, number_id)
    assert rows[fee].kind == "plan"
    assert rows[fee].source == PLAN_NUMBER_SOURCE
    assert rows[fee].plan_units == 1
    assert f"{fee}{OVER_PLAN_REF_SUFFIX}" not in rows
    assert await get_balance_cents(async_session, org) == 0


async def test_number_above_the_cap_pays_the_rest(client, async_session, monkeypatch):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=100)
    await _plan(async_session, org, numbers=1, cap=200)
    r = await _buy(client, async_session, monkeypatch, org, key, monthly=250)
    assert r.status_code == 201, r.text
    number_id = uuid.UUID(r.json()["id"])
    rows = await _rows(async_session, org)
    fee = await _fee_ref(async_session, org, number_id)
    assert rows[fee].kind == "plan"
    assert rows[f"{fee}{OVER_PLAN_REF_SUFFIX}"].amount_cents == -50
    assert await get_balance_cents(async_session, org) == 50


async def test_numbers_beyond_the_plan_are_paid_from_credits(
    client, async_session, monkeypatch
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, numbers=1)
    await _older_number(async_session, org)
    r = await _buy(client, async_session, monkeypatch, org, key, monthly=115)
    assert r.status_code == 402


async def _older_number(session, org, e164="+14155550101", state="active"):
    """A number bought before; an active one holds an included number."""
    number = PhoneNumber(
        organization_id=org,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id="PN_old",
        provisioning_state=state,
        created_at=datetime.now(timezone.utc) - timedelta(days=40),
    )
    session.add(number)
    await session.commit()
    return number


async def _pending(session, org, *, monthly=150, plan_cents=150, e164="+14155550142"):
    offer = CarrierOffer(
        provider="twilio",
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],  # no SMS setup step
        monthly_cents=monthly,
        setup_cents=0,
        readiness="ready",
    )
    number = PhoneNumber(
        organization_id=org,
        e164=offer.e164,
        country_code="US",
        number_type="local",
        capabilities=offer.capabilities,
        provider="twilio",
        provisioning_state="pending",
        provisioning_metadata={
            "offer": offer.model_dump(mode="json"),
            "billed": True,
            "plan_cents": plan_cents,
        },
    )
    session.add(number)
    await session.commit()
    return number


async def _finish(session, org, number):
    await org_lock(session, org)
    await session.refresh(number)
    number_id = number.id
    await finish_order(session, number, resource_id="PN_late")
    return await _rows(session, org), await _fee_ref(session, org, number_id)


async def test_late_order_after_the_plan_stopped_is_paid_from_credits(
    async_session,
):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    allowance = await _plan(async_session, org, numbers=1)
    number = await _pending(async_session, org)
    plan = await async_session.get(OrganizationPlan, allowance.plan_id)
    plan.status = "past_due"
    await async_session.commit()
    rows, fee = await _finish(async_session, org, number)
    assert rows[fee].kind == "debit" and rows[fee].amount_cents == -150
    # The reservation was 0 (the plan paid it all then): 150 from credits.
    assert await get_balance_cents(async_session, org) == 350


async def test_late_order_still_included_is_paid_by_the_plan(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    await _plan(async_session, org, numbers=2)
    await _older_number(async_session, org)
    number = await _pending(async_session, org)
    rows, fee = await _finish(async_session, org, number)
    assert rows[fee].kind == "plan"
    assert await get_balance_cents(async_session, org) == 500


async def test_late_order_beyond_the_included_numbers_is_paid_from_credits(
    async_session,
):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    await _plan(async_session, org, numbers=1)
    await _older_number(async_session, org)
    number = await _pending(async_session, org)
    rows, fee = await _finish(async_session, org, number)
    assert rows[fee].kind == "debit" and rows[fee].amount_cents == -150


async def test_purchase_402_names_what_credits_pay(client, async_session, monkeypatch):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=10)
    await _plan(async_session, org, numbers=1, cap=100)
    r = await _buy(client, async_session, monkeypatch, org, key, monthly=250)
    assert r.status_code == 402
    # $2.50 less the plan's $1.00, less the $0.10 balance.
    assert "at least $1.40" in r.json()["detail"]
    assert "cost $1.50 from credits" in r.json()["detail"]


async def test_failed_orders_hold_no_included_place(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    await _plan(async_session, org, numbers=1)
    await _older_number(async_session, org, state="failed")
    number = await _pending(async_session, org)
    rows, fee = await _finish(async_session, org, number)
    assert rows[fee].kind == "plan"


async def test_released_number_keeps_its_place_for_the_month(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    await _plan(async_session, org, numbers=1)
    old = await _older_number(async_session, org, state="released")
    async_session.add(
        AccountCredit(
            organization_id=org,
            kind="plan",
            channel="voice",
            amount_cents=0,
            plan_units=1,
            ref=monthly_fee_ref(org, old.id, datetime.now(timezone.utc)),
            source=PLAN_NUMBER_SOURCE,
        )
    )
    await async_session.commit()
    number = await _pending(async_session, org)
    rows, fee = await _finish(async_session, org, number)
    assert rows[fee].kind == "debit" and rows[fee].amount_cents == -150


async def test_buy_release_buy_gets_one_included_month(
    client, async_session, monkeypatch
):
    """Releasing a plan-paid number does not free its place this month: a
    second purchase pays from credits."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, numbers=1, cap=200)
    first = await _buy(client, async_session, monkeypatch, org, key, monthly=115)
    assert first.status_code == 201, first.text
    async_session.expire_all()
    number = await async_session.get(PhoneNumber, uuid.UUID(first.json()["id"]))
    number.provisioning_state = "released"
    number.released_at = datetime.now(timezone.utc)
    await async_session.commit()
    again = await _buy(client, async_session, monkeypatch, org, key, monthly=115)
    assert again.status_code == 402


async def test_newer_number_paid_this_month_keeps_its_place(async_session):
    """A number bought after this order, paid by the plan and released, still
    holds the month's included place."""
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    await _plan(async_session, org, numbers=1)
    number = await _pending(async_session, org)
    newer = await _older_number(async_session, org, state="released")
    newer.created_at = datetime.now(timezone.utc) + timedelta(minutes=1)
    async_session.add(
        AccountCredit(
            organization_id=org,
            kind="plan",
            channel="voice",
            amount_cents=0,
            plan_units=1,
            ref=monthly_fee_ref(org, newer.id, datetime.now(timezone.utc)),
            source=PLAN_NUMBER_SOURCE,
        )
    )
    await async_session.commit()
    rows, fee = await _finish(async_session, org, number)
    assert rows[fee].kind == "debit" and rows[fee].amount_cents == -150


# ---------------------------------------------------------------------------
# Number quotes: the part the plan pays


@pytest.fixture()
def no_didww(tmp_path):
    """The pinned catalog (pinned_catalog) with no DIDWW numbers."""
    (tmp_path / "didww.json").write_text('{"version": 3, "numbers": []}')


async def _quote(client, monkeypatch, key, offers):
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=(offers, [])),
    )
    resp = await client.post(
        "/numbers/quotes",
        json={"country_code": "GB", "number_type": "mobile", "capabilities": ["voice"]},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200, resp.text
    return {o["e164"]: o for o in resp.json()["offers"]}


def _gb(e164, monthly, setup=0):
    return CarrierOffer(
        provider="twilio",
        e164=e164,
        country_code="GB",
        number_type="mobile",
        capabilities=["voice"],
        monthly_cents=monthly,
        setup_cents=setup,
        readiness="ready",
    )


async def test_quote_names_what_the_plan_pays(
    client, async_session, monkeypatch, no_didww
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, numbers=1, cap=200)
    offers = await _quote(
        client,
        monkeypatch,
        key,
        [_gb("+447700900001", 115, setup=50), _gb("+447700900002", 250)],
    )
    # Up to the cap, never more than the month's fee; setup is never paid.
    assert offers["+447700900001"]["plan_cents"] == 115
    assert offers["+447700900002"]["plan_cents"] == 200
    # Decided again at purchase: the stored quote does not keep it.
    stored = (
        (
            await async_session.execute(
                select(NumberOffer.offer).where(NumberOffer.organization_id == org)
            )
        )
        .scalars()
        .all()
    )
    assert stored and all("plan_cents" not in o for o in stored)


async def test_quote_plan_part_is_zero_without_room(
    client, async_session, monkeypatch, no_didww
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, numbers=1)
    await _older_number(async_session, org)
    offers = await _quote(client, monkeypatch, key, [_gb("+447700900001", 115)])
    assert offers["+447700900001"]["plan_cents"] == 0


async def test_quote_shows_a_promised_number_only_to_its_registration(
    client, async_session, monkeypatch, no_didww
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, numbers=1, cap=200)
    vid = await _approved(async_session, org, "person", "BU_1", "Ada Lovelace")
    row = await async_session.get(CarrierVerification, vid)
    row.provider_refs = {**row.provider_refs, PLAN_PART: 115}
    await async_session.commit()
    approval = Approval(row_id=vid, subject_type="person", verification_id="BU_1")
    hers = _gb("+447700900001", 115).model_copy(
        update={"subject_types": ["person"], "approvals": [approval]}
    )
    offers = await _quote(client, monkeypatch, key, [hers, _gb("+447700900002", 115)])
    assert offers["+447700900001"]["plan_cents"] == 115
    assert offers["+447700900002"]["plan_cents"] == 0


async def test_a_promised_order_keeps_its_place_until_it_is_done(async_session):
    """An older number ordered at full price finishes first: the plan pays
    the promised one."""
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=500)
    await _plan(async_session, org, numbers=1)
    older = await _pending(async_session, org)
    promised = await _older_number(async_session, org, state="pending")
    promised.created_at = datetime.now(timezone.utc) + timedelta(minutes=1)
    promised.provisioning_metadata = {
        **(promised.provisioning_metadata or {}),
        "plan_promised": True,
    }
    await async_session.commit()
    assert await plan_number_cents(async_session, org, 115, older.id) == 0
    assert (
        await plan_number_cents(async_session, org, 115, promised.id, promised=True)
        == 115
    )


async def test_quote_plan_part_is_zero_without_a_plan(
    client, async_session, monkeypatch, no_didww
):
    _, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    offers = await _quote(client, monkeypatch, key, [_gb("+447700900001", 115)])
    assert offers["+447700900001"]["plan_cents"] == 0


async def test_quoted_plan_part_buys_with_what_credits_pay(
    client, async_session, monkeypatch, no_didww
):
    """A balance of setup plus the fee less plan_cents is enough to buy."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=50)
    await _plan(async_session, org, numbers=1, cap=100)
    offers = await _quote(client, monkeypatch, key, [_gb("+447700900001", 150)])
    o = offers["+447700900001"]
    assert o["setup_cents"] + o["monthly_cents"] - o["plan_cents"] == 50
    r = await _buy(client, async_session, monkeypatch, org, key, monthly=150)
    assert r.status_code == 201, r.text


async def test_usage_warnings_start_at_none_and_take_only_80_or_100(async_session):
    org, _, _ = await insert_org_and_key(async_session)
    row = await _plan(async_session, org)
    assert (row.warned_minutes_pct, row.warned_texts_pct, row.warned_emails_pct) == (
        0,
        0,
        0,
    )
    row.warned_texts_pct = 80
    await async_session.commit()
    row.warned_texts_pct = 50
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()
