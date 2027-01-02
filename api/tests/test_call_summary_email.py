"""Agents email a summary after each call (agents.call_summary_to): the
setting on the agents API, and the internal route the summary worker posts."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import hmac_signing
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.config import settings
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    Contact,
    Email,
    EmailDomain,
    OrganizationMember,
    Suppression,
    User,
)
from hailhq.core.providers.email.ses import SES_NOT_ACCEPTED_FAILURES
from hailhq.core.schemas import CALL_TRIAL_META, TRANSCRIPT_ERASED_META
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

SECRET = "test-internal-secret"
PATH = "/internal/agent/call-summary-email"
CALLER = "+14155550199"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr(settings, "hail_base_url", "https://hail.example")


async def _post(client, payload):
    body = json.dumps(payload).encode()
    return await client.post(
        PATH,
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hail-Signature": hmac_signing.sign(body, SECRET),
        },
    )


async def _user(s, org: uuid.UUID | None, name: str) -> str:
    """A user, a member of ``org`` when given. Their wire id."""
    now = datetime.now(timezone.utc)
    user = User(
        id=uuid.uuid4(),
        name=name,
        email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.com",
        created_at=now,
    )
    s.add(user)
    if org is not None:
        s.add(
            OrganizationMember(
                id=uuid.uuid4(),
                user_id=user.id,
                organization_id=org,
                role="owner",
                created_at=now,
            )
        )
    await s.flush()
    return f"member:{user.id}"


async def _seed(s, add_phone_number, *, summary_to=None, sender=True):
    """An ended inbound call with two turns, its agent, a member and a
    contact with an email address. Returns the call and the wire ids."""
    org = uuid.uuid4()
    member = await _user(s, org, "Ana")
    outsider = await _user(s, None, "Eve")
    contact = Contact(organization_id=org, name="Sam Lee", email="sam@a.test")
    s.add(contact)
    await s.flush()
    ids = {"member": member, "outsider": outsider, "contact": str(contact.id)}
    agent = Agent(
        organization_id=org,
        name="Northgate Dental assistant",
        system_prompt="Help.",
        call_summary_to=[ids[k] for k in (summary_to or ["member", "contact"])],
        call_summary_since=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    s.add(agent)
    number = await add_phone_number(s, org)
    if sender:
        s.add(
            EmailDomain(
                organization_id=org,
                kind="custom",
                domain="mail.a.test",
                verification_status="verified",
            )
        )
    ended = datetime.now(timezone.utc) - timedelta(minutes=1)
    await s.flush()
    call = Call(
        organization_id=org,
        agent_id=agent.id,
        to_number_id=number.id,
        from_e164=CALLER,
        to_e164=number.e164,
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider="twilio",
        voice_config={},
        answered_at=ended - timedelta(seconds=95),
        ended_at=ended,
    )
    s.add(call)
    await s.flush()
    for i, (kind, text) in enumerate(
        [
            ("agent_turn", "Hi, this is Northgate Dental."),
            ("user_turn", "I need a cleaning next Tuesday."),
        ]
    ):
        s.add(
            CallEvent(
                call_id=call.id,
                kind=kind,
                payload={"text": text},
                occurred_at=ended - timedelta(seconds=30 - i),
            )
        )
    await s.commit()
    return call, ids


async def _emails(s) -> list[Email]:
    return list((await s.execute(select(Email))).scalars())


async def test_one_email_per_person_and_none_for_others(
    client, async_session, add_phone_number, email_mock
):
    call, ids = await _seed(
        async_session, add_phone_number, summary_to=["member", "contact", "outsider"]
    )
    payload = {"call_id": str(call.id), "summary": "Sam wants a cleaning Tuesday."}
    r = await _post(client, payload)
    assert r.status_code == 200
    assert r.json()["results"] == {ids["member"]: "sent", ids["contact"]: "sent"}
    rows = await _emails(async_session)
    assert sorted(len(r.to_addresses) for r in rows) == [1, 1]
    assert "sam@a.test" in {r.to_addresses[0] for r in rows}
    row = rows[0]
    assert row.subject == f"Northgate Dental assistant: call with {CALLER}"
    assert row.metadata_["call_id"] == str(call.id)
    assert f"Caller: {CALLER}" in row.body_text
    assert "Length: 1 min 35 s" in row.body_text
    assert "Summary:\nSam wants a cleaning Tuesday." in row.body_text
    assert (
        f"Open the call: https://hail.example/console/activity?open=call%3A{call.id}"
        in row.body_text
    )
    # A retried post sends nothing more.
    r = await _post(client, payload)
    assert set(r.json()["results"].values()) == {"skipped:already_sent"}
    assert len(await _emails(async_session)) == 2


async def test_a_browser_conversation_names_no_hidden_number(
    client, async_session, add_phone_number
):
    call, _ = await _seed(async_session, add_phone_number, summary_to=["member"])
    call.transport = call.provider = "browser"
    call.direction = "inbound"
    call.from_number_id = call.to_number_id = None
    call.from_e164 = call.to_e164 = None
    await async_session.commit()
    await _post(client, {"call_id": str(call.id), "summary": "Asked for a callback."})
    (row,) = await _emails(async_session)
    assert row.subject.endswith(": conversation from the browser")
    assert "talked to your agent from the browser" in row.body_text
    assert "hidden number" not in row.subject + row.body_text


@pytest.mark.parametrize(
    "meta, sends",
    [
        ({CALL_META_BILLED: True}, False),
        # A free trial call is not billed, but its summary email is.
        ({CALL_META_BILLED: False, CALL_TRIAL_META: "dialed"}, False),
        # The self-hosted shared key.
        ({CALL_META_BILLED: False}, True),
    ],
)
async def test_without_funds_only_an_exempt_call_sends(
    client, async_session, add_phone_number, email_mock, meta, sends
):
    call, ids = await _seed(async_session, add_phone_number, summary_to=["contact"])
    call.metadata_ = meta
    await async_session.commit()
    r = await _post(client, {"call_id": str(call.id), "summary": "Hi."})
    want = "sent" if sends else "blocked:insufficient_funds"
    assert r.json()["results"] == {ids["contact"]: want}
    assert len(await _emails(async_session)) == int(sends)


async def test_an_email_ses_never_took_is_sent_again(
    client, async_session, add_phone_number, email_mock
):
    call, ids = await _seed(async_session, add_phone_number, summary_to=["member"])
    payload = {"call_id": str(call.id), "summary": "Sam wants a cleaning Tuesday."}
    assert (await _post(client, payload)).json()["results"] == {ids["member"]: "sent"}
    row = (await _emails(async_session))[0]
    row.status, row.end_reason = "failed", min(SES_NOT_ACCEPTED_FAILURES)
    await async_session.commit()
    assert (await _post(client, payload)).json()["results"] == {ids["member"]: "sent"}
    # One that may have reached the person is never sent twice.
    assert (await _post(client, payload)).json()["results"] == {
        ids["member"]: "skipped:already_sent"
    }


async def test_an_email_still_sending_is_pending(
    client, async_session, add_phone_number, email_mock
):
    """Its end is not known yet: the worker must ask again, not count it sent."""
    call, ids = await _seed(async_session, add_phone_number, summary_to=["member"])
    payload = {"call_id": str(call.id), "summary": "Sam wants a cleaning Tuesday."}
    await _post(client, payload)
    [row] = await _emails(async_session)
    row.status = "queued"
    await async_session.commit()
    assert (await _post(client, payload)).json()["results"] == {
        ids["member"]: "pending"
    }
    assert len(await _emails(async_session)) == 1


async def test_a_member_who_is_also_a_contact_gets_one_email(
    client, async_session, add_phone_number, email_mock
):
    call, ids = await _seed(async_session, add_phone_number)
    contact = await async_session.get(Contact, uuid.UUID(ids["contact"]))
    member = await async_session.get(User, uuid.UUID(ids["member"].split(":")[1]))
    contact.email = member.email.upper()
    await async_session.commit()
    payload = {"call_id": str(call.id), "summary": "Hi."}
    r = await _post(client, payload)
    assert r.json()["results"] == {ids["member"]: "sent"}
    # A retry after the list was reordered finds the email by its address.
    agent = await async_session.get(Agent, call.agent_id)
    agent.call_summary_to = [ids["contact"], ids["member"]]
    await async_session.commit()
    r = await _post(client, payload)
    assert r.json()["results"] == {ids["contact"]: "skipped:already_sent"}


async def test_without_a_summary_the_email_shows_how_the_call_started(
    client, async_session, add_phone_number, email_mock
):
    call, ids = await _seed(async_session, add_phone_number, summary_to=["member"])
    r = await _post(client, {"call_id": str(call.id), "summary": None})
    assert r.json()["results"] == {ids["member"]: "sent"}
    [row] = await _emails(async_session)
    assert "No summary could be written for this call." in row.body_text
    assert "Caller: I need a cleaning next Tuesday." in row.body_text


async def test_no_sender_sends_nothing(
    client, async_session, add_phone_number, email_mock, monkeypatch
):
    monkeypatch.setattr(settings, "hail_mail_base_domain", "")
    call, ids = await _seed(
        async_session, add_phone_number, summary_to=["member"], sender=False
    )
    r = await _post(client, {"call_id": str(call.id), "summary": "Hi."})
    assert r.json()["results"] == {ids["member"]: "skipped:no_sender"}
    assert await _emails(async_session) == []


async def test_a_first_send_keeps_its_new_sender_when_a_person_is_skipped(
    client, async_session, add_phone_number, email_mock, monkeypatch
):
    """The workspace's first email makes its sender row; a skipped person
    before the next one must not throw that row away."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.example.test")
    monkeypatch.setattr(settings, "hail_mail_from", "")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "team")
    call, ids = await _seed(
        async_session, add_phone_number, summary_to=["contact", "member"], sender=False
    )
    async_session.add(
        Suppression(
            organization_id=call.organization_id,
            channel="email",
            recipient="sam@a.test",
            reason="test",
            source="manual",
        )
    )
    await async_session.commit()
    r = await _post(client, {"call_id": str(call.id), "summary": "Hi."})
    assert r.status_code == 200, r.text
    assert r.json()["results"] == {
        ids["contact"]: "blocked:compliance",
        ids["member"]: "sent",
    }


async def test_a_live_call_sends_nothing(
    client, async_session, add_phone_number, email_mock
):
    call, _ = await _seed(async_session, add_phone_number)
    call.status = "in_progress"
    await async_session.commit()
    r = await _post(client, {"call_id": str(call.id), "summary": "Hi."})
    assert r.json()["results"] == {}
    assert await _emails(async_session) == []


async def test_a_cleared_call_sends_nothing(
    client, async_session, add_phone_number, email_mock
):
    """A summary that arrives after the call's transcript was cleared is
    neither stored nor sent."""
    call, _ = await _seed(async_session, add_phone_number)
    call.metadata_ = {TRANSCRIPT_ERASED_META: "2030-01-01T00:00:00+00:00"}
    await async_session.commit()
    r = await _post(client, {"call_id": str(call.id), "summary": "Hi."})
    assert r.status_code == 200
    assert r.json()["results"] == {}
    assert await _emails(async_session) == []


async def test_unsigned_post_is_refused(client, async_session, add_phone_number):
    call, _ = await _seed(async_session, add_phone_number)
    r = await client.post(PATH, json={"call_id": str(call.id)})
    assert r.status_code == 401


async def _since(s, agent_id: str) -> datetime | None:
    return (
        await s.execute(
            select(Agent.call_summary_since)
            .where(Agent.id == uuid.UUID(agent_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.fixture()
async def org(async_session: AsyncSession):
    org_id, _key, plain = await insert_org_and_key(async_session)
    return org_id, {"Authorization": f"Bearer {plain}"}


async def test_agents_api_saves_and_checks_summary_people(client, async_session, org):
    org_id, headers = org
    member = await _user(async_session, org_id, "Ana")
    outsider = await _user(async_session, None, "Eve")
    no_email = Contact(organization_id=org_id, name="Bo", phone_e164="+14155550142")
    async_session.add(no_email)
    await async_session.commit()

    created = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "call_summary_to": ["member:" + member.split(":")[1].upper()],
        },
    )
    assert created.status_code == 201, created.text
    agent = created.json()
    assert agent["call_summary_to"] == [member]

    for bad, message in (
        ([outsider], "member not found in this organization"),
        ([str(no_email.id)], "contact not found, or it has no email address"),
        ([member, member], "a person is listed twice"),
        (["someone@example.com"], "each entry must be a contact id"),
    ):
        r = await client.patch(
            f"/v1/agents/{agent['id']}",
            headers=headers,
            json={"call_summary_to": bad},
        )
        assert r.status_code == 422, bad
        assert message in r.text

    since = await _since(async_session, agent["id"])
    assert since is not None
    # Another edit, or the same list sent again, keeps when the list changed.
    for change in ({"name": "Front desk"}, {"call_summary_to": [member]}):
        r = await client.patch(
            f"/v1/agents/{agent['id']}", headers=headers, json=change
        )
        assert r.json()["call_summary_to"] == [member]
        assert await _since(async_session, agent["id"]) == since
    # Emptying the list keeps the mark; turning it on again moves it.
    r = await client.patch(
        f"/v1/agents/{agent['id']}", headers=headers, json={"call_summary_to": []}
    )
    assert r.json()["call_summary_to"] == []
    assert await _since(async_session, agent["id"]) == since
    r = await client.patch(
        f"/v1/agents/{agent['id']}", headers=headers, json={"call_summary_to": [member]}
    )
    assert await _since(async_session, agent["id"]) > since


async def test_a_save_drops_members_who_left(client, async_session, org):
    org_id, headers = org
    ana = await _user(async_session, org_id, "Ana")
    bo = await _user(async_session, org_id, "Bo")
    await async_session.commit()
    created = await client.post(
        "/v1/agents",
        headers=headers,
        json={"name": "Desk", "system_prompt": "Help.", "call_summary_to": [ana, bo]},
    )
    url = f"/v1/agents/{created.json()['id']}"
    await async_session.execute(
        delete(OrganizationMember).where(
            OrganizationMember.user_id == uuid.UUID(ana.split(":")[1])
        )
    )
    await async_session.commit()
    r = await client.patch(url, headers=headers, json={"name": "Front desk"})
    assert r.status_code == 200, r.text
    assert r.json()["call_summary_to"] == [bo]


async def test_a_caller_id_that_is_no_number_is_not_named(
    client, async_session, add_phone_number, email_mock
):
    call, ids = await _seed(async_session, add_phone_number, summary_to=["member"])
    call.from_e164 = "Withheld"
    await async_session.commit()
    r = await _post(client, {"call_id": str(call.id), "summary": "Hi."})
    assert r.json()["results"] == {ids["member"]: "sent"}
    [row] = await _emails(async_session)
    assert row.subject == "Northgate Dental assistant: call with a hidden number"
    assert "Withheld" not in row.body_text


async def test_links_a_caller_steers_stay_out_but_numbers_stay(
    client, async_session, add_phone_number, email_mock
):
    call, ids = await _seed(async_session, add_phone_number, summary_to=["member"])
    summary = (
        "Sam asks the team to log in at pay-portal.example.net or "
        "https://pay.example.net/x or 203.0.113.5:8080/pay, email "
        "sam@else.example. Call back on "
        "+1 415 555 0142."
    )
    r = await _post(client, {"call_id": str(call.id), "summary": summary})
    assert r.json()["results"] == {ids["member"]: "sent"}
    [row] = await _emails(async_session)
    assert "example.net" not in row.body_text
    assert "sam@else.example" not in row.body_text
    assert "203.0.113.5" not in row.body_text
    assert "email [link or email address removed] Call back" in row.body_text
    assert "Call back on +1 415 555 0142." in row.body_text
