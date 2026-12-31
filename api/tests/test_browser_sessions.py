"""Start and stop a conversation from the browser, and what its agent may
send: a phone call's rules, to the signed-in person's own contacts."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import call as mock_call

import jwt
import pytest
from hailhq.api import welcome_calls
from hailhq.core import browser_calls
from hailhq.core.browser_calls import browser_identity, close_unanswered
from hailhq.core.config import settings
from hailhq.core.hmac_signing import sign
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHandoverContact,
    Call,
    Contact,
    Email,
    EmailDomain,
    OrganizationMember,
    PhoneCheck,
    PhoneNumber,
    UsageEvent,
    User,
    WebhookDelivery,
    WebhookSubscription,
    WelcomeCall,
)
from livekit import api
from sqlalchemy import select

SECRET = "browser-test-secret"
MINE = "sam.lee@example.test"
PHONE = "+14155550123"


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_api_key", "test-key")
    monkeypatch.setattr(
        settings, "livekit_api_secret", "test-secret-long-enough-for-hmac-testing"
    )
    monkeypatch.setattr(settings, "livekit_url", "wss://test.livekit.cloud")
    # Money is on: a new workspace talks on its free minutes.
    monkeypatch.setattr(browser_calls, "quotes_enabled", lambda: True)


@pytest.fixture(autouse=True)
def _rooms(livekit_mock):
    async def create(call_id):
        return f"hail-{call_id}"

    livekit_mock.create_room.side_effect = create


async def post(client, path, body):
    raw = json.dumps(body).encode()
    return await client.post(
        path,
        content=raw,
        headers={
            "content-type": "application/json",
            "x-hail-signature": sign(raw, SECRET),
        },
    )


async def seed(db, *, verified=True):
    org, uid = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    agent = Agent(
        organization_id=org,
        name="Reception",
        system_prompt="Collect a callback request.",
        voice_config={},
        tools=[],
    )
    db.add_all(
        [
            agent,
            User(
                id=uid,
                name="Sam Lee",
                email=MINE,
                email_verified=verified,
                created_at=now,
            ),
            OrganizationMember(
                id=uuid.uuid4(),
                user_id=uid,
                organization_id=org,
                role="owner",
                created_at=now,
            ),
        ]
    )
    if verified:
        db.add(
            PhoneCheck(
                organization_id=org,
                phone_e164=PHONE,
                method="sms",
                created_at=now - timedelta(minutes=2),
                verified_at=now,
            )
        )
    await db.commit()
    return {
        "organization_id": str(org),
        "agent_id": str(agent.id),
        "request_id": str(uuid.uuid4()),
        "email_recipient": MINE.upper(),
        "sms_recipient": PHONE,
    }


START = "/internal/browser-sessions"
STOP = "/internal/browser-sessions/stop"


async def test_start_lets_one_person_talk_in_one_room(
    client, async_session, livekit_mock
):
    body = await seed(async_session)
    response = await post(client, START, body)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["id"] == body["request_id"]
    assert (data["free"], data["seconds"]) == (True, 300)
    claims = jwt.decode(data["token"], options={"verify_signature": False})
    assert claims["sub"] == browser_identity(uuid.UUID(data["id"]))
    grants = claims["video"]
    assert grants["canPublishSources"] == ["microphone"]
    assert grants["canPublishData"] is False
    assert grants["room"] == f"hail-{data['id']}"
    call = await async_session.get(Call, uuid.UUID(data["id"]))
    assert call.metadata_["browser_contacts"] == {"email": MINE, "sms": PHONE}
    sent = livekit_mock.dispatch_agent.await_args.kwargs
    assert sent["room_name"] == f"hail-{data['id']}"
    assert sent["metadata"]["transport"] == "browser"
    assert sent["metadata"]["browser_identity"] == claims["sub"]


async def test_contacts_nobody_confirmed_are_dropped(
    client, async_session, livekit_mock
):
    body = await seed(async_session, verified=False)
    response = await post(client, START, body)
    call = await async_session.get(Call, uuid.UUID(response.json()["id"]))
    assert call.metadata_["browser_contacts"] == {}


async def test_only_the_website_and_only_its_workspace(
    client, async_session, livekit_mock
):
    body = await seed(async_session)
    assert (await client.post(START, json=body)).status_code in (401, 403)
    other = {**body, "organization_id": str(uuid.uuid4())}
    refused = await post(client, START, other)
    assert refused.status_code == 404
    assert refused.json() == {"refused": "agent_missing"}
    started = (await post(client, START, body)).json()
    stop = {"organization_id": other["organization_id"], "id": started["id"]}
    assert (await post(client, STOP, stop)).status_code == 404
    livekit_mock.delete_room.assert_not_awaited()


async def test_a_second_start_is_refused(client, async_session, livekit_mock):
    body = await seed(async_session)
    assert (await post(client, START, body)).status_code == 200
    again = await post(client, START, body)
    assert (again.status_code, again.json()) == (409, {"refused": "already_started"})
    tab = await post(client, START, {**body, "request_id": str(uuid.uuid4())})
    assert (tab.status_code, tab.json()) == (409, {"refused": "already_running"})


async def test_a_workspace_out_of_credits_is_told_so(
    client, async_session, livekit_mock
):
    body = await seed(async_session)
    org = uuid.UUID(body["organization_id"])
    for kind, cents in (("credit", 500), ("debit", -500)):
        async_session.add(
            AccountCredit(
                organization_id=org,
                kind=kind,
                channel="credit" if kind == "credit" else "voice",
                amount_cents=cents,
                source="test",
            )
        )
    await async_session.commit()
    refused = await post(client, START, body)
    assert (refused.status_code, refused.json()) == (402, {"refused": "no_credits"})


@pytest.mark.parametrize("step", ["create_room", "dispatch_agent"])
async def test_a_failed_start_closes_the_call_and_keeps_the_free_minutes(
    client, async_session, livekit_mock, step
):
    body = await seed(async_session)
    org = uuid.UUID(body["organization_id"])
    async_session.add(
        WebhookSubscription(
            organization_id=org,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["call.failed"],
        )
    )
    await async_session.commit()
    getattr(livekit_mock, step).side_effect = RuntimeError("no")
    refused = await post(client, START, body)
    assert (refused.status_code, refused.json()) == (503, {"refused": "not_started"})
    livekit_mock.delete_room.assert_awaited()
    call = await async_session.get(
        Call, uuid.UUID(body["request_id"]), populate_existing=True
    )
    assert call.status == "failed" and call.ended_at is not None
    (sent,) = (await async_session.scalars(select(WebhookDelivery))).all()
    assert sent.event_type == "call.failed"
    getattr(livekit_mock, step).side_effect = None
    again = await post(client, START, {**body, "request_id": str(uuid.uuid4())})
    assert again.json()["seconds"] == 300


@pytest.mark.parametrize("room_gone", [False, True])
async def test_stop_before_the_agent_answered(
    client, async_session, livekit_mock, room_gone
):
    body = await seed(async_session)
    started = (await post(client, START, body)).json()
    if room_gone:
        livekit_mock.delete_room.side_effect = api.TwirpError(
            "not_found", "gone", status=404
        )
    stop = {"organization_id": body["organization_id"], "id": started["id"]}
    for _ in range(2):  # the page and its closing tab may both ask
        response = await post(client, STOP, stop)
        assert response.json() == {"id": started["id"], "status": "canceled"}
    livekit_mock.cancel_dispatches.assert_awaited_once_with(f"hail-{started['id']}")
    # Asked again, it deletes again: the first delete may have failed.
    assert [c.args for c in livekit_mock.delete_room.await_args_list] == [
        (f"hail-{started['id']}",)
    ] * 2


async def test_stop_leaves_an_answered_call_for_the_voicebot_to_bill(
    client, async_session, livekit_mock
):
    body = await seed(async_session)
    started = (await post(client, START, body)).json()
    call = await async_session.get(
        Call, uuid.UUID(started["id"]), populate_existing=True
    )
    call.status = "in_progress"
    call.answered_at = datetime.now(timezone.utc)
    await async_session.commit()
    stop = {"organization_id": body["organization_id"], "id": started["id"]}
    response = await post(client, STOP, stop)
    assert response.json()["status"] == "in_progress"
    livekit_mock.cancel_dispatches.assert_not_awaited()
    # The person leaves before the room goes: the voicebot sees a hang-up.
    room = f"hail-{started['id']}"
    assert livekit_mock.mock_calls[-2:] == [
        mock_call.remove_participant(room, f"browser-{started['id']}"),
        mock_call.delete_room(room),
    ]


@pytest.mark.parametrize("room_here", [True, False])
async def test_an_ended_room_holds_up_no_new_talk(
    client, async_session, livekit_mock, room_here
):
    body = await seed(async_session)
    started = (await post(client, START, body)).json()
    call = await async_session.get(
        Call, uuid.UUID(started["id"]), populate_existing=True
    )
    call.status, call.answered_at = "in_progress", datetime.now(timezone.utc)
    call.max_duration_seconds = 100
    await async_session.commit()
    livekit_mock.room_exists.return_value = room_here
    again = await post(client, START, {**body, "request_id": str(uuid.uuid4())})
    if room_here:
        assert again.json() == {"refused": "already_running"}
    else:
        # Its own free minutes stay counted until it is closed.
        assert again.json()["seconds"] == 200


async def test_stopped_while_it_starts_gives_no_way_in(
    client, async_session, livekit_mock
):
    body = await seed(async_session)

    async def dispatch(**_):
        call = await async_session.get(Call, uuid.UUID(body["request_id"]))
        assert await close_unanswered(async_session, call, failure=None)
        await async_session.commit()
        return "AD_1"

    livekit_mock.dispatch_agent.side_effect = dispatch
    response = await post(client, START, body)
    assert (response.status_code, response.json()) == (503, {"refused": "not_started"})
    livekit_mock.cancel_dispatches.assert_awaited_once()
    livekit_mock.delete_room.assert_awaited_once()


async def test_stop_closes_the_row_before_it_touches_the_room(
    client, async_session, livekit_mock
):
    body = await seed(async_session)
    started = (await post(client, START, body)).json()
    call_id = uuid.UUID(started["id"])
    seen = []

    async def cancel(_room):
        call = await async_session.get(Call, call_id, populate_existing=True)
        seen.append(call.status)
        raise RuntimeError("LiveKit did not answer")

    livekit_mock.cancel_dispatches.side_effect = cancel
    stop = {"organization_id": body["organization_id"], "id": started["id"]}
    assert (await post(client, STOP, stop)).json()["status"] == "canceled"
    assert seen == ["canceled"]
    livekit_mock.delete_room.assert_awaited_once()


# What its agent may do ---------------------------------------------------


async def talk(db, *, free=True, contacts=None, funded=False):
    body = await seed(db)
    org = uuid.UUID(body["organization_id"])
    call = Call(
        organization_id=org,
        agent_id=uuid.UUID(body["agent_id"]),
        transport="browser",
        provider="browser",
        direction="inbound",
        status="in_progress",
        answered_at=datetime.now(timezone.utc),
        max_duration_seconds=300,
        voice_config={},
        metadata_={
            "billed": not free,
            "browser_trial": free,
            "browser_contacts": {"email": MINE} if contacts is None else contacts,
        },
    )
    db.add_all(
        [
            call,
            EmailDomain(
                organization_id=org,
                kind="hail_mail",
                domain="demo+workspace@mail.example.test",
                local_prefix_workspace="demo",
                local_prefix_name="workspace",
                verification_status="verified",
                dns_records=[],
            ),
            Contact(
                organization_id=org,
                name="Alex Kim",
                email="alex.kim@example.test",
                phone_e164="+14155550188",
            ),
        ]
    )
    if funded:
        db.add(
            AccountCredit(
                organization_id=org,
                kind="credit",
                channel="credit",
                amount_cents=1000,
                source="test",
            )
        )
    await db.commit()
    return call


def _email(call, to):
    return {
        "call_id": str(call.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "recipient_name": to,
        "subject": "Your callback",
        "body_text": "We call you back today.",
    }


async def test_a_free_talk_emails_the_person_and_charges_nothing(
    client, async_session, email_mock
):
    call = await talk(async_session)
    response = await post(client, "/internal/agent/send-email", _email(call, "me"))
    assert response.json()["ok"] is True, response.text
    sent = (await async_session.scalars(select(Email))).one()
    assert sent.to_addresses == [MINE]
    assert sent.subject == _email(call, "me")["subject"]  # no phone call words
    assert (await async_session.scalars(select(UsageEvent))).all() == []


@pytest.mark.parametrize("to", ["Alex Kim", "Sam Lee"])
async def test_a_free_talk_emails_nobody_by_name(client, async_session, email_mock, to):
    call = await talk(async_session)
    response = await post(client, "/internal/agent/send-email", _email(call, to))
    assert response.json()["ok"] is False
    email_mock.send_email.assert_not_awaited()


@pytest.mark.parametrize("contacts", [{"email": MINE}, {"sms": PHONE}, {}])
async def test_a_free_talk_emails_no_spelled_address(
    client, async_session, email_mock, contacts
):
    call = await talk(async_session, contacts=contacts)
    body = {**_email(call, "me"), "email_address": "stranger@example.test"}
    response = await post(client, "/internal/agent/send-email", body)
    assert response.json()["ok"] is False
    email_mock.send_email.assert_not_awaited()


async def test_a_paid_talk_emails_like_a_phone_call(client, async_session, email_mock):
    call = await talk(async_session, free=False, funded=True)
    for to in ("me", "Alex Kim"):
        response = await post(client, "/internal/agent/send-email", _email(call, to))
        assert response.json()["ok"] is True, response.text
    sent = {tuple(e.to_addresses) for e in await async_session.scalars(select(Email))}
    assert sent == {(MINE,), ("alex.kim@example.test",)}
    for email in await async_session.scalars(select(Email)):
        assert email.subject == "Your callback"
        assert email.body_text == "We call you back today."
    assert len((await async_session.scalars(select(UsageEvent))).all()) == 2


async def test_a_spelled_address_works_with_only_a_phone_on_file(
    client, async_session, email_mock
):
    call = await talk(async_session, free=False, funded=True, contacts={"sms": PHONE})
    body = {**_email(call, "me"), "email_address": "sam.lee@example.org"}
    response = await post(client, "/internal/agent/send-email", body)
    assert response.json()["ok"] is True, response.text
    # The reader learns why it came, in words true for the browser.
    sent = (await async_session.scalars(select(Email))).one()
    assert sent.subject.startswith("From a conversation")
    assert sent.subject.endswith(": Your callback")
    assert "someone gave this email address during a conversation" in sent.body_text
    assert "phone" not in sent.body_text


@pytest.mark.parametrize("free", [True, False])
async def test_a_text_goes_to_no_other_phone(client, async_session, sms_mock, free):
    """The route takes no number: a said one cannot reach it."""
    call = await talk(async_session, free=free, funded=not free, contacts={})
    body = {
        "call_id": str(call.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "body": "See you at 3.",
    }
    response = await post(client, "/internal/agent/send-sms", body)
    assert response.json()["ok"] is False
    response = await post(
        client, "/internal/agent/send-sms", {**body, "to": "+14155550188"}
    )
    assert response.status_code == 422
    sms_mock.send_sms.assert_not_awaited()


async def test_a_text_with_no_confirmed_phone_says_so(client, async_session, sms_mock):
    call = await talk(async_session, free=False, funded=True)
    response = await post(
        client,
        "/internal/agent/send-sms",
        {
            "call_id": str(call.id),
            "tool_invocation_id": str(uuid.uuid4()),
            "body": "See you at 3.",
        },
    )
    assert response.json()["ok"] is False
    assert "no confirmed phone" in response.json()["spoken"]
    sms_mock.send_sms.assert_not_awaited()


async def test_a_handover_rings_nobody_and_names_the_person(
    client, async_session, sms_mock, email_mock
):
    call = await talk(async_session, free=False, funded=True)
    contact = (await async_session.scalars(select(Contact))).one()
    async_session.add(
        AgentHandoverContact(
            agent_id=call.agent_id, contact_id=contact.id, note="Billing", position=0
        )
    )
    await async_session.commit()
    body = {
        "call_id": str(call.id),
        "contact_id": str(contact.id),
    }
    response = await post(client, "/internal/agent/handover", body)
    data = response.json()
    assert data["ok"] is False and "Alex Kim" in data["spoken"]
    assert "no phone rings" in data["spoken"]
    for channel in ("sms", "email"):
        notice = {
            **body,
            "tool_invocation_id": str(uuid.uuid4()),
            "reason": "a billing question",
        }
        response = await post(client, f"/internal/agent/handover-{channel}", notice)
        assert response.json() == {channel: "skipped:browser_call"}
    sms_mock.send_sms.assert_not_awaited()
    email_mock.send_email.assert_not_awaited()


def _passes(livekit_mock) -> bool:
    sent = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    return sent.get("pass_to_phone", False)


async def _person(db, body) -> None:
    """Someone the agent can pass callers to."""
    contact = Contact(
        organization_id=uuid.UUID(body["organization_id"]),
        name="Sam Lee",
        phone_e164=PHONE,
    )
    db.add(contact)
    await db.flush()
    db.add(
        AgentHandoverContact(
            agent_id=uuid.UUID(body["agent_id"]),
            contact_id=contact.id,
            note="Owner",
            position=0,
        )
    )
    await db.commit()


async def _line(db, e164="+12025550100") -> None:
    """A pool line for the call after the talk. The dial keeps one spare."""
    db.add(
        PhoneNumber(
            organization_id=None,
            e164=e164,
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="twilio",
            provider_resource_id="PN_pool",
            provisioning_state="active",
            is_pool=True,
        )
    )
    await db.commit()


async def test_the_signup_talk_passes_the_call_on(client, async_session, livekit_mock):
    body = await seed(async_session)
    await _line(async_session)
    await _line(async_session, "+12025550101")
    await _person(async_session, body)
    response = await post(client, START, {**body, "ring_user_id": str(uuid.uuid4())})
    assert response.status_code == 200, response.text
    # A minute stays for the call after it.
    assert response.json()["seconds"] == 240
    assert response.json()["pass_to_phone"] is True
    assert _passes(livekit_mock)


@pytest.mark.parametrize(
    "why",
    ["not_proved", "ran", "opted_out", "nobody", "cap", "no_line", "no_spare_line"],
)
async def test_the_agent_never_promises_a_ring_that_will_not_come(
    client, async_session, livekit_mock, monkeypatch, why
):
    body = await seed(async_session, verified=why != "not_proved")
    if why != "no_line":
        await _line(async_session)
    if why not in ("no_line", "no_spare_line"):
        await _line(async_session, "+12025550101")
    if why != "nobody":
        await _person(async_session, body)
    if why == "cap":
        monkeypatch.setattr(welcome_calls, "HOURLY_CAP", 0)
    user = uuid.uuid4()
    if why in ("ran", "opted_out"):
        async_session.add(
            WelcomeCall(
                kind="sample" if why == "ran" else "welcome",
                user_id=user,
                organization_id=uuid.uuid4(),
                phone_e164="+12025550188",
                first_name="Sam",
                workspace_name="Northgate Dental",
                email=MINE,
                status="answered",
                due_at=datetime.now(timezone.utc),
                opted_out_at=(
                    datetime.now(timezone.utc) if why == "opted_out" else None
                ),
            )
        )
        await async_session.commit()
    response = await post(client, START, {**body, "ring_user_id": str(user)})
    assert response.status_code == 200, response.text
    assert response.json()["pass_to_phone"] is False
    assert not _passes(livekit_mock)
