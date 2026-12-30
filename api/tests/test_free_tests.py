"""The free calls and emails of a workspace that never paid, through the
routes and the worker that spend them: one budget, only to what the person
proved, and none of it once the workspace paid."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.api import welcome_calls as worker
from hailhq.core import free_tests
from hailhq.core import welcome_calls as rules
from hailhq.core.browser_calls import Opened, Refusal, open_browser_call
from hailhq.core.call_limits import outbound_call_backstop
from hailhq.core.config import settings
from hailhq.core.free_tests import FREE_CALL_SECONDS, FREE_EMAIL_LIMIT
from hailhq.core.models import (
    AccountCredit,
    Call,
    Email,
    EmailDomain,
    PhoneNumber,
    UsageEvent,
    WelcomeCall,
)
from sqlalchemy import select, update

from .conftest import insert_org_and_key
from .test_internal_agent_trial import SECRET
from .test_internal_agent_trial import _post as _agent_post
from .test_welcome_call_samples import (  # noqa: F401
    Mailer,
    _agent,
    _dispatched,
    _read,
    _sample_row,
    writer,
)
from .test_welcome_calls import (  # noqa: F401
    PHONE,
    SPARE_POOL_E164,
    _make_due,
    _pool,
    _prove,
    _reload,
    _settle,
    internal_secret_set,
)


@pytest.fixture(autouse=True)
def rate(monkeypatch) -> dict[str, int]:
    """What a minute costs. Hail's own service: the website prices calls."""
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    kept = {"micros": 10_000}
    for name in ("worst_minute_micros", "call_minute_micros"):
        monkeypatch.setattr(free_tests, name, lambda *_a: kept["micros"])
    return kept


async def _pays(session, org) -> None:
    session.add(
        AccountCredit(
            organization_id=org,
            kind="credit",
            channel="credit",
            amount_cents=1000,
            source="test",
            ref=f"test-{uuid.uuid4()}",
        )
    )
    await session.commit()


async def _talk(session, agent):
    return await open_browser_call(
        session,
        organization_id=agent.organization_id,
        agent_id=agent.id,
        request_id=uuid.uuid4(),
        contacts={},
    )


async def _ended(session, call_id, seconds: float) -> None:
    # A little while ago: the test run waits for a call's last events.
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    await session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status="completed",
            end_reason="normal_hangup",
            answered_at=now - timedelta(seconds=seconds),
            ended_at=now,
        )
    )
    await session.execute(
        update(PhoneNumber)
        .where(PhoneNumber.reserved_call_id == call_id)
        .values(reserved_call_id=None)
    )
    await session.commit()


async def _lines(session) -> None:
    await _pool(session)
    await _pool(session, SPARE_POOL_E164)


async def test_a_talk_and_the_test_run_share_the_seconds(
    async_session, livekit_mock, session_factory
) -> None:
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    talk = await _talk(async_session, agent)
    assert isinstance(talk, Opened)
    await _ended(async_session, talk.call.id, 100)

    row = await _sample_row(async_session, agent=agent, steps=["agent", "passed"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    first = await async_session.get(Call, row.last_call_id)
    # 200 left, one minute kept for the passed call.
    assert first.max_duration_seconds == 140
    assert _dispatched(livekit_mock)["max_duration_seconds"] == 140
    dial = livekit_mock.create_sip_participant.await_args.kwargs
    assert dial["max_call_duration_seconds"] == outbound_call_backstop(140)

    await _ended(async_session, first.id, 140)
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.step == 1
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    second = await async_session.get(Call, row.last_call_id)
    assert second.id != first.id and second.max_duration_seconds == 60
    await _ended(async_session, second.id, 60)
    assert await _talk(async_session, agent) is Refusal.FREE_USED


async def test_a_used_up_budget_skips_the_calls_and_says_so(
    client, async_session, livekit_mock
) -> None:
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    talk = await _talk(async_session, agent)
    await _ended(async_session, talk.call.id, FREE_CALL_SECONDS)
    row = await _sample_row(
        async_session, agent=agent, steps=["agent"], email_status="scheduled"
    )
    assert await worker.dial_next(livekit_mock)
    livekit_mock.dispatch_agent.assert_not_awaited()
    row = await _reload(async_session, row)
    out = (await _read(client, row.id, row.organization_id)).json()
    assert out["call_status"] == "skipped" and out["free_calls_used"] is True
    # The text and the email still go.
    assert row.email_status == "scheduled"


async def test_a_live_talk_makes_the_test_run_wait(async_session, livekit_mock) -> None:
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    talk = await _talk(async_session, agent)
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    assert row.due_at <= datetime.now(timezone.utc) + worker.FREE_CALL_RETRY

    await _ended(async_session, talk.call.id, 30)
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    call = await async_session.get(
        Call, (await _reload(async_session, row)).last_call_id
    )
    assert call.max_duration_seconds == rules.MAX_DURATION_SECONDS


async def test_the_trial_status_says_when_another_free_call_holds_the_rest(
    client, async_session, livekit_mock
) -> None:
    """GET /calls/trial and POST /calls agree: both wait for a live talk."""
    await _lines(async_session)
    org, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    agent = await _agent(async_session, org)
    await _prove(async_session, org)
    headers = {"Authorization": f"Bearer {plain}"}
    talk = await _talk(async_session, agent)
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["calls_left"] > 0 and trial["in_progress"] is True
    body = {"to": PHONE, "system_prompt": "Say hi.", "recipient_consent": True}
    refused = await client.post("/calls", json=body, headers=headers)
    assert refused.status_code == 429, refused.text

    await _ended(async_session, talk.call.id, 30)
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["in_progress"] is False
    placed = await client.post("/calls", json=body, headers=headers)
    assert placed.status_code == 201, placed.text


async def test_a_test_run_call_makes_a_talk_wait(async_session, livekit_mock) -> None:
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    talk = await _talk(async_session, agent)
    await _ended(async_session, talk.call.id, 60)
    assert await worker.dial_next(livekit_mock)
    assert (await _reload(async_session, row)).status == "calling"
    assert await _talk(async_session, agent) is Refusal.ALREADY_RUNNING


async def test_two_starts_at_once_never_take_the_same_seconds(
    client, async_session, session_factory, livekit_mock
) -> None:
    await _lines(async_session)
    org, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    agent = await _agent(async_session, org)
    await _prove(async_session, org)

    async def talk():
        async with session_factory() as s:
            return await _talk(s, agent)

    body = {"to": PHONE, "system_prompt": "Say hi.", "recipient_consent": True}
    await asyncio.gather(
        talk(),
        client.post("/calls", json=body, headers={"Authorization": f"Bearer {plain}"}),
    )
    async_session.expire_all()
    calls = (await async_session.scalars(select(Call))).all()
    assert sum(c.max_duration_seconds for c in calls) <= FREE_CALL_SECONDS


@pytest.mark.parametrize("micros, seconds", [(10_000, 240), (200_000, 110)])
async def test_a_costly_phone_gets_a_shorter_test_run_call(
    async_session, livekit_mock, rate, micros, seconds
) -> None:
    rate["micros"] = micros
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    call = await async_session.get(
        Call, (await _reload(async_session, row)).last_call_id
    )
    assert call.max_duration_seconds == seconds


async def test_a_phone_above_the_minute_cost_gets_no_trial_call(
    client, async_session, livekit_mock, rate
) -> None:
    rate["micros"] = rules.SAMPLE_CALL_MAX_MINUTE_MICROS + 1
    await _lines(async_session)
    org, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _prove(async_session, org)
    resp = await client.post(
        "/calls",
        json={"to": PHONE, "system_prompt": "Say hi.", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    livekit_mock.dispatch_agent.assert_not_awaited()
    # GET /calls/trial does not offer it either.
    trial = await client.get(
        "/calls/trial", headers={"Authorization": f"Bearer {plain}"}
    )
    assert trial.json()["phones"] == []


@pytest.mark.parametrize("dear_first", [True, False])
async def test_a_line_too_dear_for_the_rest_leaves_the_call_to_another(
    async_session, livekit_mock, monkeypatch, dear_first
) -> None:
    """The rest pays for a minute on one line and not on the other."""
    lines = [await _pool(async_session), await _pool(async_session, SPARE_POOL_E164)]
    dear, cheap = lines if dear_first else lines[::-1]
    rates = {dear.e164: 400_000, cheap.e164: 50_000}
    for name in ("worst_minute_micros", "call_minute_micros"):
        monkeypatch.setattr(free_tests, name, lambda _p, line, _to: rates[line])
    agent = await _agent(async_session, uuid.uuid4())
    async_session.add(
        Call(
            organization_id=agent.organization_id,
            provider=dear.provider,
            from_number_id=dear.id,
            from_e164=dear.e164,
            to_e164=PHONE,
            direction="outbound",
            status="completed",
            end_reason="normal_hangup",
            voice_config={},
            max_duration_seconds=60,
            answered_at=datetime.now(timezone.utc) - timedelta(seconds=90),
            ended_at=datetime.now(timezone.utc) - timedelta(seconds=60),
            metadata_={"call_trial": "dialed"},
        )
    )
    await async_session.commit()
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling"
    call = await async_session.get(Call, row.last_call_id)
    assert call.from_e164 == cheap.e164


async def _earlier_call(session, org, monkeypatch, *, rate: int, now: int) -> None:
    """One minute used at ``rate`` to another phone; ``PHONE`` costs ``now``."""
    line = await _pool(session)
    earlier = "+14155550188"
    for name in ("worst_minute_micros", "call_minute_micros"):
        monkeypatch.setattr(
            free_tests, name, lambda _p, _from, to: rate if to == earlier else now
        )
    ended = datetime.now(timezone.utc) - timedelta(minutes=1)
    session.add(
        Call(
            organization_id=org,
            provider=line.provider,
            from_number_id=line.id,
            from_e164=line.e164,
            to_e164=earlier,
            direction="outbound",
            status="completed",
            end_reason="normal_hangup",
            voice_config={},
            max_duration_seconds=110,
            answered_at=ended - timedelta(seconds=50),
            ended_at=ended,
            metadata_={"call_trial": "dialed"},
        )
    )
    await session.commit()


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "rate, now, fits",
    [
        # A dear call took most of the money: a minute at a lower rate fits.
        (400_000, 50_000, True),
        # A call at a low rate, then a phone with a higher one: none fits.
        (150_000, 400_000, False),
    ],
)
async def test_the_trial_status_prices_the_next_call(
    client, async_session, livekit_mock, monkeypatch, rate, now, fits, live
) -> None:
    """GET /calls/trial and POST /calls agree when rates differ by phone."""
    org, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _prove(async_session, org)
    await _earlier_call(async_session, org, monkeypatch, rate=rate, now=now)
    if live:
        talk = await _free_talk(async_session, org)
        talk.max_duration_seconds = 60
        await async_session.commit()
    headers = {"Authorization": f"Bearer {plain}"}
    trial = (await client.get("/calls/trial", headers=headers)).json()
    placed = await client.post(
        "/calls",
        json={"to": PHONE, "system_prompt": "Say hi.", "recipient_consent": True},
        headers=headers,
    )
    assert placed.status_code == (201 if fits else 429 if live else 422), placed.text
    assert trial["phones"] == [PHONE]
    assert trial["in_progress"] is (live and not fits)
    assert (trial["calls_left"] > 0) is (fits or live)


async def test_the_trial_status_lists_only_the_phones_that_still_fit(
    client, async_session, monkeypatch
) -> None:
    org, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _prove(async_session, org)
    await _prove(async_session, org, "+14155550188")
    await _earlier_call(async_session, org, monkeypatch, rate=400_000, now=50_000)
    headers = {"Authorization": f"Bearer {plain}"}
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["calls_left"] > 0 and trial["phones"] == [PHONE]


async def test_a_test_run_with_no_money_for_its_phone_says_so(
    client, async_session, livekit_mock, monkeypatch
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    org = agent.organization_id
    await _earlier_call(async_session, org, monkeypatch, rate=150_000, now=400_000)
    # A spare line: the worker keeps one for customers' own calls.
    await _pool(async_session, SPARE_POOL_E164)
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    livekit_mock.dispatch_agent.assert_not_awaited()
    row = await _reload(async_session, row)
    out = (await _read(client, row.id, org)).json()
    assert out["call_status"] == "skipped" and out["free_calls_used"] is True


async def test_a_workspace_that_paid_gets_no_free_test(
    client, async_session, livekit_mock, writer  # noqa: F811
) -> None:
    await _lines(async_session)
    org, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    agent = await _agent(async_session, org)
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=["agent"],
        text_status="scheduled",
        email_status="scheduled",
    )
    await _pays(async_session, org)
    assert await worker.dial_next(livekit_mock)
    mail = Mailer()
    while await worker.send_next_sample_message(mail):
        pass
    row = await _reload(async_session, row)
    assert (row.status, row.text_status, row.email_status) == (
        "refused",
        "skipped",
        "skipped",
    )
    out = (await _read(client, row.id, org)).json()
    assert out["free_calls_used"] is False

    headers = {"Authorization": f"Bearer {plain}"}
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["available"] is False and trial["calls_left"] == 0
    resp = await client.post(
        "/calls",
        json={"to": PHONE, "system_prompt": "Say hi.", "recipient_consent": True},
        headers=headers,
    )
    assert resp.status_code == 422, resp.text
    assert "free" not in resp.text
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_a_free_call_going_when_the_workspace_pays_stays_free(
    async_session, livekit_mock, session_factory
) -> None:
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent", "passed"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    first = row.last_call_id
    await _pays(async_session, row.organization_id)
    await _ended(async_session, first, 30)
    call = await async_session.get(Call, first, populate_existing=True)
    assert call.metadata_["billed"] is False
    await _settle(session_factory)
    row = await _reload(async_session, row)
    await _make_due(async_session, row)
    # The next step does not ring.
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused" and row.last_call_id == first


async def _free_talk(session, org) -> Call:
    call = Call(
        organization_id=org,
        transport="browser",
        provider="browser",
        direction="inbound",
        status="in_progress",
        max_duration_seconds=FREE_CALL_SECONDS,
        voice_config={},
        metadata_={
            "browser_trial": True,
            "billed": False,
            "browser_contacts": {"email": "sam@example.com"},
        },
    )
    session.add(call)
    await session.commit()
    return call


async def _domain(session, org) -> EmailDomain:
    domain = await session.scalar(
        select(EmailDomain).where(EmailDomain.organization_id == org)
    )
    if domain is None:
        domain = EmailDomain(
            organization_id=org,
            kind="custom",
            domain=f"mail-{org.hex[:8]}.a.test",
            verification_status="verified",
        )
        session.add(domain)
        await session.commit()
    return domain


async def _sent_emails(session, org, call, n: int) -> None:
    domain = await _domain(session, org)
    for _ in range(n):
        session.add(
            Email(
                organization_id=org,
                email_domain_id=domain.id,
                direction="outbound",
                status="sent",
                from_address="agent@example.com",
                to_addresses=["sam@example.com"],
                subject="Hi",
                body_text="Hello",
                metadata_={"call_id": str(call.id)},
            )
        )
    await session.commit()


async def _ended_talk_emails(session, org, n: int) -> None:
    """``n`` free emails sent on an earlier free talk."""
    past = await _free_talk(session, org)
    await _sent_emails(session, org, past, n)
    await _ended(session, past.id, 10)


async def _asks_for_email(client, call) -> dict:
    return await _agent_post(
        client,
        "/internal/agent/send-email",
        {
            "call_id": str(call.id),
            "tool_invocation_id": str(uuid.uuid4()),
            "recipient_name": "me",
            "subject": "Your appointment",
            "body_text": "See you on Monday.",
        },
    )


async def test_free_emails_end_at_the_limit(client, async_session, email_mock) -> None:
    org = uuid.uuid4()
    await _ended_talk_emails(async_session, org, FREE_EMAIL_LIMIT - 1)
    call = await _free_talk(async_session, org)
    assert (await _asks_for_email(client, call))["ok"] is True
    sent = email_mock.send_email.await_args.kwargs
    assert sent["to_addresses"] == ["sam@example.com"]
    refused = await _asks_for_email(client, call)
    assert refused["ok"] is False and "free test" in refused["spoken"]
    assert email_mock.send_email.await_count == 1


async def test_the_test_run_email_counts_in_the_same_limit(
    async_session, writer  # noqa: F811
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    await _ended_talk_emails(async_session, agent.organization_id, FREE_EMAIL_LIMIT)
    row = await _sample_row(
        async_session, agent=agent, steps=[], email_status="scheduled"
    )
    mail = Mailer()
    while await worker.send_next_sample_message(mail):
        pass
    assert (await _reload(async_session, row)).email_status == "skipped"


async def test_emails_of_a_talk_are_billed_once_the_workspace_pays(
    client, async_session, email_mock
) -> None:
    org = uuid.uuid4()
    await _domain(async_session, org)
    call = await _free_talk(async_session, org)
    usage = select(UsageEvent).where(UsageEvent.channel == "email")
    assert (await _asks_for_email(client, call))["ok"] is True
    assert (await async_session.scalars(usage)).all() == []
    await _pays(async_session, org)
    assert (await _asks_for_email(client, call))["ok"] is True
    assert len((await async_session.scalars(usage)).all()) == 1


async def test_the_test_run_reaches_no_phone_that_was_not_proved(
    async_session, livekit_mock, sms_mock
) -> None:
    await _lines(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=["agent"],
        text_status="scheduled",
        proved=False,
    )
    # Another workspace's proof is not this one's.
    await _prove(async_session, uuid.uuid4())
    await worker.dial_next(livekit_mock)
    while await worker.send_next_sample_message(None):
        pass
    livekit_mock.dispatch_agent.assert_not_awaited()
    sms_mock.send_sms.assert_not_awaited()
    assert (await _reload(async_session, row)).last_call_id is None
    assert (await async_session.scalars(select(WelcomeCall))).one().id == row.id
