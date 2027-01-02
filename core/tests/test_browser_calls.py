"""open_browser_call: who may start, what pays, and what the voicebot gets."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hailhq.core import browser_calls, inbound_calls
from hailhq.core.billing import (
    CALL_META_BILLED,
    CALL_META_DOCUMENTS,
    CALL_META_PLAN_ONLY,
)
from hailhq.core.browser_calls import (
    FREE_TALKS_AT_ONCE,
    SETUP_SECONDS,
    Opened,
    Refusal,
    open_browser_call,
)
from hailhq.core.config import settings
from hailhq.core.free_tests import FREE_CALL_SECONDS, MIN_PHONE_SECONDS
from hailhq.core.integrations.store import Where, business_numbers
from hailhq.core.internal_webhook import CallQuote
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHandoverContact,
    Call,
    CallBalanceHold,
    CallFlow,
    CallFlowNode,
    ChannelSuspension,
    Contact,
    OrganizationKnowledge,
    OrganizationPlan,
    PhoneNumber,
    PlanAllowance,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.plans import live_phone_calls
from hailhq.core.testing.knowledge import add_document_row
from sqlalchemy import select

STANDARD = CallQuote(Decimal(15), Decimal(0), Decimal(1), Decimal(15))
PREMIUM = CallQuote(Decimal(30), Decimal(0), Decimal(2), Decimal(30))


@pytest.fixture(autouse=True)
def website(monkeypatch: pytest.MonkeyPatch) -> list:
    """Billing on, with hail-website's prices. Returns the quotes asked."""
    asked: list = []

    async def quote(org, legs, *, documents=False):
        asked.append((legs, documents))
        return PREMIUM if documents else STANDARD

    async def name(_org):
        return "Northgate Dental"

    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 900)
    monkeypatch.setattr(browser_calls, "quote_call_price", quote)
    monkeypatch.setattr(inbound_calls, "fetch_organization_name", name)
    return asked


async def _agent(session, org=None, **over) -> Agent:
    fields = {
        "organization_id": org or uuid.uuid4(),
        "name": "Front desk",
        "system_prompt": "Book appointments.",
        "first_message": "How can I help?",
        "voice_config": {"voice_id": "v1", "language": "fr"},
        "tools": ["end_call"],
        "max_duration_seconds": 600,
    }
    agent = Agent(**{**fields, **over})
    session.add(agent)
    await session.commit()
    return agent


async def _credits(session, org, cents, channel="credit") -> None:
    session.add(
        AccountCredit(
            organization_id=org,
            kind="credit" if cents > 0 else "debit",
            channel=channel,
            amount_cents=cents,
            source="test",
            ref=f"test-{uuid.uuid4()}",
        )
    )
    await session.commit()


async def _plan(session, org, minutes) -> None:
    now = datetime.now(timezone.utc)
    plan = OrganizationPlan(
        organization_id=org,
        tier="pro",
        step_hours=10,
        billing_interval="month",
        status="active",
        stripe_customer_id="cus_test",
        stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
        started_at=now - timedelta(days=3),
        current_period_end=now + timedelta(days=27),
    )
    session.add(plan)
    await session.flush()
    session.add(
        PlanAllowance(
            organization_id=org,
            plan_id=plan.id,
            period_start=now - timedelta(days=3),
            period_end=now + timedelta(days=27),
            included_minutes=Decimal(minutes),
            used_minutes=Decimal(0),
            included_texts=0,
            included_emails=0,
            included_numbers=1,
            text_countries=["US"],
            number_fee_cap_cents=Decimal(200),
        )
    )
    await session.commit()


async def _open(session, agent, *, org=None, request_id=None, contacts=None, **over):
    return await open_browser_call(
        session,
        organization_id=org or agent.organization_id,
        agent_id=agent.id,
        request_id=request_id or uuid.uuid4(),
        contacts=contacts or {},
        **over,
    )


async def _end(session, call, seconds, status="completed") -> None:
    now = datetime.now(timezone.utc)
    call.status = status
    call.end_reason = "normal_hangup"
    call.answered_at = now - timedelta(seconds=seconds) if seconds else None
    call.ended_at = now
    await session.commit()


async def test_credits_pay_and_are_held(async_session, website) -> None:
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 1000)
    opened = await _open(async_session, agent)
    assert isinstance(opened, Opened)
    call = opened.call
    assert (call.transport, call.provider, call.direction) == (
        "browser",
        "browser",
        "inbound",
    )
    assert (call.from_e164, call.to_e164) == (None, None)
    assert call.status == "ringing" and call.livekit_room == f"hail-{call.id}"
    assert call.max_duration_seconds == 600
    assert call.metadata_[CALL_META_BILLED] is True
    assert call.metadata_["browser_trial"] is False
    assert CALL_META_PLAN_ONLY not in call.metadata_
    held = await async_session.get(CallBalanceHold, call.id)
    assert held.cents == 11 * 15 and held.plan_minutes == 0
    assert website == [
        (
            [
                {
                    "direction": "inbound",
                    "carrier": "browser",
                    "number_e164": "",
                    "caller_e164": "",
                }
            ],
            False,
        )
    ]


async def test_credits_cut_the_time(async_session) -> None:
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 31)
    opened = await _open(async_session, agent)
    assert opened.call.max_duration_seconds == 110  # 2 minutes less the goodbye


async def test_plan_minutes_pay_first(async_session) -> None:
    agent = await _agent(async_session)
    await _plan(async_session, agent.organization_id, 5)
    opened = await _open(async_session, agent)
    call = opened.call
    assert call.max_duration_seconds == 290
    assert call.metadata_[CALL_META_PLAN_ONLY] is True
    held = await async_session.get(CallBalanceHold, call.id)
    assert held.plan_minutes == 5 and held.cents == 0


async def test_documents_raise_the_price(async_session, website) -> None:
    agent = await _agent(async_session)
    org = agent.organization_id
    await _credits(async_session, org, 1000)
    async_session.add(OrganizationKnowledge(organization_id=org))
    await add_document_row(async_session, org)
    await async_session.commit()
    opened = await _open(async_session, agent)
    assert opened.call.metadata_[CALL_META_DOCUMENTS] is True
    assert website[0][1] is True
    held = await async_session.get(CallBalanceHold, opened.call.id)
    assert held.cents == 11 * 30


async def test_never_paid_gets_the_free_minutes_once(async_session, website) -> None:
    agent = await _agent(async_session)
    first = await _open(async_session, agent)
    assert first.call.max_duration_seconds == FREE_CALL_SECONDS
    assert first.call.metadata_["browser_trial"] is True
    assert first.call.metadata_[CALL_META_BILLED] is False
    assert await async_session.get(CallBalanceHold, first.call.id) is None
    assert website == []  # nothing to price
    await _end(async_session, first.call, 100)
    # Another agent of the workspace shares them.
    other = await _agent(async_session, agent.organization_id, name="Support")
    second = await _open(async_session, other)
    assert 198 <= second.call.max_duration_seconds <= 200
    await _end(async_session, second.call, 1000)  # counts its limit at most
    assert await _open(async_session, agent) is Refusal.FREE_USED


async def test_free_minutes_never_renew(async_session) -> None:
    agent = await _agent(async_session)
    first = await _open(async_session, agent)
    await _end(async_session, first.call, FREE_CALL_SECONDS)
    first.call.requested_at -= timedelta(days=400)
    first.call.answered_at -= timedelta(days=400)
    first.call.ended_at -= timedelta(days=400)
    await async_session.commit()
    assert await _open(async_session, agent) is Refusal.FREE_USED


async def test_rows_from_before_keep_their_used_time(async_session) -> None:
    agent = await _agent(async_session)
    first = await _open(async_session, agent)
    await _end(async_session, first.call, 0, status="canceled")
    first.call.metadata_ = {**first.call.metadata_, "browser_used_ms": 240_000}
    await async_session.commit()
    second = await _open(async_session, agent)
    assert second.call.max_duration_seconds == 60


async def test_a_talk_nobody_joined_uses_nothing(async_session) -> None:
    agent = await _agent(async_session)
    first = await _open(async_session, agent)
    await _end(async_session, first.call, 0, status="canceled")
    second = await _open(async_session, agent)
    assert second.call.max_duration_seconds == FREE_CALL_SECONDS


async def test_a_late_talk_is_closed_before_the_next_opens(async_session) -> None:
    """Only one of the two can still be answered, so the free minutes are
    counted once."""
    agent = await _agent(async_session)
    first = await _open(async_session, agent)
    first.call.requested_at -= timedelta(seconds=SETUP_SECONDS + 1)
    await async_session.commit()
    second = await _open(async_session, agent)
    assert second.call.max_duration_seconds == FREE_CALL_SECONDS
    await async_session.refresh(first.call)
    assert (first.call.status, first.call.answered_at) == ("canceled", None)


async def test_agent_limit_also_cuts_the_free_minutes(async_session) -> None:
    agent = await _agent(async_session, max_duration_seconds=60)
    opened = await _open(async_session, agent)
    assert opened.call.max_duration_seconds == 60


async def test_paid_workspace_without_credits_is_refused(async_session) -> None:
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 500)
    await _credits(async_session, agent.organization_id, -500, channel="voice")
    assert await _open(async_session, agent) is Refusal.NO_CREDITS


async def test_money_still_held_by_a_finished_talk_is_not_missing_credit(
    async_session,
) -> None:
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 100)
    first = (await _open(async_session, agent)).call
    first.status, first.answered_at = "in_progress", datetime.now(timezone.utc)
    await async_session.commit()
    again = await open_browser_call(
        async_session,
        organization_id=agent.organization_id,
        agent_id=agent.id,
        request_id=uuid.uuid4(),
        contacts={},
        roomless=[first.id],
    )
    assert again is Refusal.ALREADY_RUNNING


async def test_a_free_talk_waiting_for_its_close_has_not_used_the_minutes(
    async_session,
) -> None:
    agent = await _agent(async_session)
    first = (await _open(async_session, agent)).call
    first.status, first.answered_at = "in_progress", datetime.now(timezone.utc)
    await async_session.commit()
    ask = {
        "organization_id": agent.organization_id,
        "agent_id": agent.id,
        "contacts": {},
    }
    again = await open_browser_call(
        async_session, request_id=uuid.uuid4(), roomless=[first.id], **ask
    )
    assert again is Refusal.ALREADY_RUNNING
    await async_session.rollback()
    await _end(async_session, first, 20)
    opened = await open_browser_call(async_session, request_id=uuid.uuid4(), **ask)
    assert opened.call.max_duration_seconds == FREE_CALL_SECONDS - 20


async def test_the_clock_follows_the_agents_number(async_session) -> None:
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 10_000)
    for e164, answers in (("+442071838750", None), ("+14155550100", agent.id)):
        async_session.add(
            PhoneNumber(
                organization_id=agent.organization_id,
                e164=e164,
                country_code="US",
                number_type="local",
                provider="twilio",
                provisioning_state="active",
                voice_agent_id=answers,
            )
        )
        await async_session.commit()
    opened = await _open(async_session, agent)
    assert opened.metadata["business_e164"] == "+14155550100"
    # The calendar tools read the same zone.
    where = Where(agent.organization_id, "call", opened.call.id)
    assert await business_numbers(async_session, where) == ["+14155550100"]


async def test_the_clock_follows_a_number_that_rings_a_phone_first(
    async_session,
) -> None:
    """The flow reaches the agent after a ring, so ``voice_agent_id`` is empty."""
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 10_000)
    numbers = []
    for e164 in ("+442071838750", "+14155550100"):
        number = PhoneNumber(
            organization_id=agent.organization_id,
            e164=e164,
            country_code="US",
            number_type="local",
            provider="twilio",
            provisioning_state="active",
        )
        async_session.add(number)
        await async_session.commit()
        numbers.append(number)
    flow = CallFlow(
        organization_id=agent.organization_id, phone_number_id=numbers[1].id
    )
    async_session.add(flow)
    await async_session.flush()
    async_session.add(
        CallFlowNode(flow_id=flow.id, key="agent", kind="agent", agent_id=agent.id)
    )
    await async_session.commit()
    opened = await _open(async_session, agent)
    assert opened.metadata["business_e164"] == "+14155550100"


async def test_a_plan_counts_as_paid(async_session) -> None:
    agent = await _agent(async_session)
    await _plan(async_session, agent.organization_id, 0)
    assert await _open(async_session, agent) is Refusal.NO_CREDITS


async def test_a_plan_never_paid_keeps_the_free_minutes(async_session) -> None:
    agent = await _agent(async_session)
    await _plan(async_session, agent.organization_id, 0)
    plan = (await async_session.scalars(select(OrganizationPlan))).one()
    plan.status, plan.ended_at = "incomplete_expired", datetime.now(timezone.utc)
    await async_session.commit()
    opened = await _open(async_session, agent)
    assert opened.call.max_duration_seconds == FREE_CALL_SECONDS


async def test_a_talk_whose_agent_was_lost_uses_nothing(async_session) -> None:
    agent = await _agent(async_session)
    first = (await _open(async_session, agent)).call
    await _end(async_session, first, 400, status="failed")
    first.end_reason = "sweeper_timeout"
    await async_session.commit()
    opened = await _open(async_session, agent)
    assert opened.call.max_duration_seconds == FREE_CALL_SECONDS


async def test_unknown_price_is_refused(async_session, monkeypatch) -> None:
    async def none(*_a, **_k):
        return None

    monkeypatch.setattr(browser_calls, "quote_call_price", none)
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 500)
    assert await _open(async_session, agent) is Refusal.PRICE_UNKNOWN


async def test_self_host_runs_to_the_agent_limit(async_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "hail_internal_secret", "")
    agent = await _agent(async_session)
    opened = await _open(async_session, agent)
    assert opened.call.max_duration_seconds == 600
    assert opened.call.metadata_["browser_trial"] is False


async def test_agent_of_another_workspace(async_session) -> None:
    agent = await _agent(async_session)
    refused = await _open(async_session, agent, org=uuid.uuid4())
    assert refused is Refusal.AGENT_MISSING


async def test_agent_with_calls_off_can_be_tested(async_session) -> None:
    agent = await _agent(async_session, voice_enabled=False)
    assert isinstance(await _open(async_session, agent), Opened)


async def test_suspended_workspace(async_session) -> None:
    agent = await _agent(async_session)
    async_session.add(
        ChannelSuspension(
            organization_id=agent.organization_id, channel="voice", reason="test"
        )
    )
    await async_session.commit()
    assert await _open(async_session, agent) is Refusal.SUSPENDED


async def test_one_at_a_time_and_one_per_request(async_session) -> None:
    agent = await _agent(async_session)
    request = uuid.uuid4()
    first = await _open(async_session, agent, request_id=request)
    assert (
        await _open(async_session, agent, request_id=request) is Refusal.ALREADY_STARTED
    )
    assert await _open(async_session, agent) is Refusal.ALREADY_RUNNING
    # Nobody joined it: it stops blocking before the sweeper closes it.
    first.call.requested_at -= timedelta(seconds=60)
    await async_session.commit()
    assert isinstance(await _open(async_session, agent), Opened)


async def test_two_starts_at_once_open_one(async_session, session_factory) -> None:
    agent = await _agent(async_session)
    await _credits(async_session, agent.organization_id, 1000)

    async def start():
        async with session_factory() as db:
            return await _open(db, agent)

    results = await asyncio.gather(*(start() for _ in range(4)))
    assert sum(isinstance(r, Opened) for r in results) == 1
    assert [r for r in results if not isinstance(r, Opened)] == [
        Refusal.ALREADY_RUNNING
    ] * 3


async def test_free_talks_at_once_over_all_workspaces(async_session) -> None:
    for _ in range(FREE_TALKS_AT_ONCE):
        assert isinstance(
            await _open(async_session, await _agent(async_session)), Opened
        )
    assert await _open(async_session, await _agent(async_session)) is Refusal.BUSY
    # A workspace that pays never waits for them.
    paying = await _agent(async_session)
    await _credits(async_session, paying.organization_id, 1000)
    assert isinstance(await _open(async_session, paying), Opened)


async def test_takes_no_place_in_the_call_limit(async_session) -> None:
    agent = await _agent(async_session)
    await _open(async_session, agent)
    assert await live_phone_calls(async_session, agent.organization_id) == 0


async def test_webhook_says_browser(async_session) -> None:
    agent = await _agent(async_session)
    async_session.add(
        WebhookSubscription(
            organization_id=agent.organization_id,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["call.received"],
        )
    )
    await async_session.commit()
    opened = await _open(async_session, agent)
    sent = (await async_session.scalars(select(WebhookDelivery))).one()
    assert sent.payload["data"]["id"] == str(opened.call.id)
    assert sent.payload["data"]["transport"] == "browser"
    assert sent.payload["data"]["from"] is None


async def test_contacts_are_kept_for_the_tools(async_session) -> None:
    agent = await _agent(async_session)
    opened = await _open(
        async_session, agent, contacts={"email": "sam@example.com", "sms": None}
    )
    assert opened.call.metadata_["browser_contacts"] == {"email": "sam@example.com"}


async def test_the_voicebot_gets_what_a_phone_call_gets(
    async_session, monkeypatch
) -> None:
    """The same agent on both: every key that shapes the agent is equal."""
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    agent = await _agent(async_session)
    org = agent.organization_id
    await _credits(async_session, org, 10_000)
    contact = Contact(organization_id=org, name="Alex Kim", phone_e164="+14155550123")
    async_session.add(contact)
    await async_session.flush()
    async_session.add(
        AgentHandoverContact(
            agent_id=agent.id, contact_id=contact.id, note="Billing", position=0
        )
    )
    number = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provider="twilio",
        provisioning_state="active",
        voice_agent_id=agent.id,
    )
    async_session.add(number)
    await async_session.commit()

    phone = await inbound_calls.open_inbound_call(
        async_session,
        inbound_calls.SipAttributes(
            dialed="+14155550100",
            caller="+14155550188",
            trunk_id="ST_in_tw",
            room_name="hail-in-abc",
            provider_call_sid="sip-call-1",
        ),
    )
    browser = await _open(async_session, agent)
    assert isinstance(phone, inbound_calls.Accepted) and isinstance(browser, Opened)
    of_the_call = {"call_id", "from_e164", "to_e164", "business_e164"}
    of_the_flow = {"flow", "flow_step", "agents", "skip_forward"}
    same = phone.metadata.keys() - of_the_call - of_the_flow
    assert {"system_prompt", "tools", "first_message", "voice_config"} <= same
    assert {k: browser.metadata[k] for k in same} == {
        k: phone.metadata[k] for k in same
    }
    assert browser.metadata["handover_targets"]
    row = await async_session.get(Call, browser.call.id)
    first = await async_session.get(Call, phone.metadata["call_id"])
    for key in ("recording_enabled", "recording_status", "recording_retention_days"):
        assert row.metadata_[key] == first.metadata_[key]
    # No transcript choice in the workspace: neither call carries one.
    assert "transcript_retention_days" not in row.metadata_
    assert "transcript_retention_days" not in first.metadata_


async def _person(session, agent: Agent) -> None:
    """Someone the agent can pass callers to."""
    contact = Contact(
        organization_id=agent.organization_id,
        name="Sam Lee",
        phone_e164="+12025550123",
    )
    session.add(contact)
    await session.flush()
    session.add(
        AgentHandoverContact(
            agent_id=agent.id, contact_id=contact.id, note="Owner", position=0
        )
    )
    await session.commit()


async def test_an_agent_with_nobody_to_pass_callers_to_passes_none(
    async_session,
) -> None:
    opened = await _open(async_session, await _agent(async_session), pass_to_phone=True)
    assert "pass_to_phone" not in opened.metadata


async def test_a_free_talk_that_passes_the_call_on_leaves_time_for_that_call(
    async_session,
) -> None:
    agent = await _agent(async_session)
    await _person(async_session, agent)
    opened = await _open(async_session, agent, keep_call=True, pass_to_phone=True)
    assert isinstance(opened, Opened)
    assert opened.metadata["pass_to_phone"] is True
    assert opened.metadata["max_duration_seconds"] == (
        FREE_CALL_SECONDS - MIN_PHONE_SECONDS
    )
    assert opened.call.max_duration_seconds == FREE_CALL_SECONDS - MIN_PHONE_SECONDS


async def test_other_talks_do_not_pass_the_call_on(async_session) -> None:
    opened = await _open(async_session, await _agent(async_session))
    assert "pass_to_phone" not in opened.metadata
