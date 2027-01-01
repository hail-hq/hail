"""The next setup steps after a conversation from the browser: what Hail
writes, where it goes, and that each way is used once per workspace."""

import itertools
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import setup_steps
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHandoverContact,
    Call,
    Contact,
    Email,
    FileUpload,
    KnowledgeDocument,
    PhoneNumber,
    Sms,
)
from hailhq.core.sms_trial import TRIAL_FOOTER, TRIAL_PREFIX, text_segments
from sqlalchemy import select

from .conftest import seed_sms_trial, verify_trial_phone
from .test_browser_sessions import (  # noqa: F401
    MINE,
    PHONE,
    START,
    _config,
    _rooms,
    post,
    seed,
    talk,
)

PATH = "/internal/agent/setup-steps"


def _ask(call, way, **more):
    return {
        "call_id": str(call.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "way": way,
        **more,
    }


async def _trial_phone(db, org):
    await seed_sms_trial(db)
    await verify_trial_phone(db, org, PHONE)


async def _end(db, call, *, ago=timedelta()):
    call.status = "completed"
    call.end_reason = "normal_hangup"
    call.ended_at = datetime.now(timezone.utc) - ago
    await db.commit()


async def _rows(db, model):
    return (await db.scalars(select(model))).all()


async def test_the_steps_go_by_email_once(client, async_session, email_mock):
    call = await talk(async_session)
    answer = (await post(client, PATH, _ask(call, "email"))).json()
    assert answer["ok"] is True
    assert "by email" in answer["spoken"] and MINE not in answer["spoken"]
    (sent,) = await _rows(async_session, Email)
    assert sent.to_addresses == [MINE]
    assert sent.subject.endswith("steps to get your AI agent working")
    assert sent.body_text.startswith("Hi Sam Lee,")
    assert "1. Open https://hail.so/welcome" in sent.body_text
    again = (await post(client, PATH, _ask(call, "email"))).json()
    assert again["ok"] is False and "already" in again["spoken"]
    assert email_mock.send_email.await_count == 1


async def test_a_retry_of_the_same_request_sends_nothing_new(
    client, async_session, email_mock
):
    call = await talk(async_session)
    body = _ask(call, "email")
    first = (await post(client, PATH, body)).json()
    assert (await post(client, PATH, body)).json() == first
    assert email_mock.send_email.await_count == 1


async def test_the_steps_go_by_text_to_the_trial_phone(client, async_session, sms_mock):
    """One trial text, then the email is still open: each way once."""
    call = await talk(async_session, contacts={"email": MINE, "sms": PHONE})
    await _trial_phone(async_session, call.organization_id)
    answer = (await post(client, PATH, _ask(call, "text"))).json()
    assert answer["ok"] is True, answer
    (sent,) = await _rows(async_session, Sms)
    assert sent.to_e164 == PHONE and sent.body.startswith(TRIAL_PREFIX)
    assert "1. Open https://hail.so/welcome" in sent.body
    assert (await post(client, PATH, _ask(call, "text"))).json()["ok"] is False
    assert (await post(client, PATH, _ask(call, "email"))).json()["ok"] is True
    assert sms_mock.send_sms.await_count == 1


async def test_no_text_without_a_trial_phone(client, async_session, sms_mock):
    call = await talk(async_session, contacts={"email": MINE, "sms": PHONE})
    answer = (await post(client, PATH, _ask(call, "text"))).json()
    assert answer["ok"] is False and "by email" in answer["spoken"]
    sms_mock.send_sms.assert_not_awaited()


async def test_hails_own_email_after_the_talk(client, async_session, email_mock):
    call = await talk(async_session)
    await _end(async_session, call)
    # The agent's tool is over with the call.
    assert (await post(client, PATH, _ask(call, "email"))).json()["ok"] is False
    after = _ask(call, "email", after_call=True)
    assert (await post(client, PATH, after)).json()["ok"] is True
    assert email_mock.send_email.await_count == 1


@pytest.mark.parametrize("why", ["text sent", "old", "never joined", "by text"])
async def test_hail_sends_none_by_itself(
    client, async_session, email_mock, sms_mock, why
):
    call = await talk(async_session, contacts={"email": MINE, "sms": PHONE})
    await _trial_phone(async_session, call.organization_id)
    way = "email"
    if why == "text sent":
        assert (await post(client, PATH, _ask(call, "text"))).json()["ok"] is True
        sms_mock.send_sms.reset_mock()
    if why == "never joined":
        call.answered_at = None
    if why == "by text":
        way = "text"  # only a yes on the conversation allows a text
    await _end(
        async_session, call, ago=timedelta(hours=1) if why == "old" else timedelta()
    )
    answer = await post(client, PATH, _ask(call, way, after_call=True))
    assert answer.json()["ok"] is False
    email_mock.send_email.assert_not_awaited()
    sms_mock.send_sms.assert_not_awaited()


async def test_steps_that_did_not_arrive_are_never_called_sent(
    client, async_session, email_mock, sms_mock
):
    """A failed text is not tried again and not called received, and Hail's
    own email still goes after the conversation."""
    call = await talk(async_session, contacts={"email": MINE, "sms": PHONE})
    await _trial_phone(async_session, call.organization_id)
    assert (await post(client, PATH, _ask(call, "text"))).json()["ok"] is True
    (sent,) = await _rows(async_session, Sms)
    sent.status = "undelivered"
    await async_session.commit()
    again = (await post(client, PATH, _ask(call, "text"))).json()
    assert again["ok"] is False and "not sent" in again["spoken"]
    assert sms_mock.send_sms.await_count == 1
    await _end(async_session, call)
    after = _ask(call, "email", after_call=True)
    assert (await post(client, PATH, after)).json()["ok"] is True
    assert email_mock.send_email.await_count == 1


async def test_a_customers_own_metadata_never_breaks_the_check(async_session):
    org = uuid.uuid4()
    async_session.add(
        Email(
            organization_id=org,
            from_address="a@mail.example.test",
            to_addresses=[MINE],
            subject="x",
            body_text="x",
            status="sent",
            provider="ses",
            direction="inbound",
            metadata_={setup_steps.SETUP_STEPS_META: "step two"},
        )
    )
    await async_session.commit()
    assert await setup_steps.ways_used(async_session, org) == set()


async def test_a_workspace_that_paid_gets_no_steps(client, async_session, email_mock):
    call = await talk(async_session)
    async_session.add(
        AccountCredit(
            organization_id=call.organization_id,
            kind="credit",
            channel="credit",
            amount_cents=1000,
            source="stripe",
            ref="test",
        )
    )
    await async_session.commit()
    assert (await post(client, PATH, _ask(call, "email"))).json()["ok"] is False
    paid = await talk_again(async_session, call, free=False)
    assert (await post(client, PATH, _ask(paid, "email"))).json()["ok"] is False
    email_mock.send_email.assert_not_awaited()


async def talk_again(db, call, *, free):
    again = Call(
        organization_id=call.organization_id,
        agent_id=call.agent_id,
        transport="browser",
        provider="browser",
        direction="inbound",
        status="in_progress",
        answered_at=datetime.now(timezone.utc),
        voice_config={},
        metadata_={"browser_trial": free, "browser_contacts": {"email": MINE}},
    )
    db.add(again)
    await db.commit()
    return again


def _dispatched(livekit_mock):
    return livekit_mock.dispatch_agent.await_args.kwargs["metadata"]


async def test_the_talk_carries_the_name_and_the_ways_left(
    client, async_session, livekit_mock
):
    body = await seed(async_session)
    org = uuid.UUID(body["organization_id"])
    await _trial_phone(async_session, org)
    assert (await post(client, START, body)).status_code == 200
    sent = _dispatched(livekit_mock)
    assert sent["signed_in"] == {"name": "Sam Lee", "email": True}
    assert sent["setup_steps"] == ["text", "email"]
    call = await async_session.get(Call, uuid.UUID(body["request_id"]))
    # The name stays out of the row, which the API and webhooks show.
    assert "Sam Lee" not in str(call.metadata_)


async def test_a_way_already_used_is_not_offered(client, async_session, livekit_mock):
    body = await seed(async_session)
    async_session.add(
        Email(
            organization_id=uuid.UUID(body["organization_id"]),
            from_address="a@mail.example.test",
            to_addresses=[MINE],
            subject="x",
            body_text="x",
            status="failed",
            provider="ses",
            direction="inbound",
            metadata_={setup_steps.SETUP_STEPS_META: True},
        )
    )
    await async_session.commit()
    assert (await post(client, START, body)).status_code == 200
    assert "setup_steps" not in _dispatched(livekit_mock)


async def test_email_is_not_offered_once_the_free_ones_are_used(
    client, async_session, livekit_mock, monkeypatch
):
    monkeypatch.setattr("hailhq.core.browser_calls.FREE_EMAIL_LIMIT", 0)
    body = await seed(async_session)
    assert (await post(client, START, body)).status_code == 200
    assert "setup_steps" not in _dispatched(livekit_mock)


@pytest.mark.parametrize("left, ways", [(1, ["email"]), (2, ["text", "email"])])
async def test_a_text_is_offered_only_when_the_steps_fit_what_is_left(
    client, async_session, livekit_mock, monkeypatch, left, ways
):
    monkeypatch.setattr("hailhq.core.sms_trial.SMS_TRIAL_LIMIT", left)
    body = await seed(async_session)
    await _trial_phone(async_session, uuid.UUID(body["organization_id"]))
    assert (await post(client, START, body)).status_code == 200
    assert _dispatched(livekit_mock)["setup_steps"] == ways


async def test_an_address_not_confirmed_still_tells_the_name(
    client, async_session, livekit_mock
):
    body = await seed(async_session, verified=False)
    assert (await post(client, START, body)).status_code == 200
    sent = _dispatched(livekit_mock)
    assert sent["signed_in"] == {"name": "Sam Lee", "email": False}
    assert "setup_steps" not in sent


@pytest.mark.parametrize(
    "hands_over, files, number, voice",
    list(itertools.product([False, True], repeat=4)),
)
async def test_every_workspace_gets_3_to_6_steps(
    async_session, hands_over, files, number, voice
):
    org = uuid.uuid4()
    agent = Agent(
        organization_id=org,
        name="Reception",
        system_prompt="Hi.",
        voice_config={},
        voice_enabled=voice,
    )
    async_session.add(agent)
    await async_session.flush()
    if hands_over:
        contact = Contact(organization_id=org, name="Alex Kim", phone_e164=PHONE)
        async_session.add(contact)
        await async_session.flush()
        async_session.add(
            AgentHandoverContact(
                agent_id=agent.id, contact_id=contact.id, note="Owner", position=0
            )
        )
    if files:
        upload = FileUpload(
            organization_id=org,
            filename="prices.txt",
            content_type="text/plain",
            size_bytes=5,
            sha256="0" * 64,
            s3_key="knowledge/prices.txt",
            purpose="knowledge_document",
            uploaded_at=datetime.now(timezone.utc),
        )
        async_session.add(upload)
        await async_session.flush()
        async_session.add(
            KnowledgeDocument(
                organization_id=org,
                file_upload_id=upload.id,
                name="prices.txt",
                content_type="text/plain",
                size_bytes=5,
                status="held",
            )
        )
    if number:
        async_session.add(
            PhoneNumber(
                organization_id=org,
                e164="+14155550144",
                country_code="US",
                number_type="local",
                capabilities=["voice"],
                provider="twilio",
                provider_resource_id="PN_x",
                provisioning_state="active",
            )
        )
    await async_session.commit()
    steps = await setup_steps.steps_left(async_session, org, agent)
    assert 3 <= len(steps) <= 6
    assert ("Confirm your phone with a code" in steps) is hands_over
    assert ("Add files your agent can answer from" in steps) is not files
    assert ("Pick a phone number for your agent" in steps) is not number
    assert ("Call your number" in steps[-1]) is voice
    text = f"{TRIAL_PREFIX}{setup_steps.text_body(steps)}{TRIAL_FOOTER}"
    assert text_segments(text) <= setup_steps.TEXT_SEGMENTS
