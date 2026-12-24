"""Trial texts from agent sends: in-call and email-run ``send_sms``, the
handover notice, and browser conversations. Only the workspace's verified
trial phone gets one, from Hail's trial number, with prefix and footer."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.api.routes.internal.agent import (
    _SPOKEN_NOT_ALLOWED,
    _SPOKEN_SMS_SENT,
    _SPOKEN_SMS_UNCONFIGURED,
)
from hailhq.core import hmac_signing, text_agent
from hailhq.core.agent_tools.send_sms import MAX_BODY_CHARS as SMS_MAX_BODY_CHARS
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.config import settings
from hailhq.core.handover import handover_sms_text
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHandoverContact,
    AgentSendLog,
    AuditLog,
    Call,
    ChannelSuspension,
    Contact,
    Email,
    EmailDomain,
    Organization,
    OrganizationMember,
    PhoneNumber,
    Sms,
    UsageEvent,
    User,
)
from hailhq.core.sms_ingest import ingest_inbound_sms
from hailhq.core.sms_registration_gate import BLOCK_MESSAGE
from hailhq.core.sms_trial import (
    SMS_TRIAL_LIMIT,
    SMS_TRIAL_META_KEY,
    TRIAL_FOOTER,
    TRIAL_PREFIX,
)
from sqlalchemy import delete, select, update

from .conftest import (
    approve_us_sms,
    seed_sms_trial,
    seed_trial_texts,
    set_sms_trial,
    verify_trial_phone,
)

SECRET = "test-internal-secret"
TRIAL_E164 = "+18005550199"
PHONE = "+14155550142"
OTHER_PHONE = "+14155550143"
OWN_NUMBER = "+14155550144"
COUNTERPART = "+14155550145"
VOICE_NUMBER = "+14155550146"
NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
MAX_TRIAL_CHARS = SMS_MAX_BODY_CHARS - len(TRIAL_PREFIX) - len(TRIAL_FOOTER)

SITES = ["in_call", "email_run", "handover", "browser"]
REFUSED = {
    "in_call": {"ok": False, "spoken": _SPOKEN_SMS_UNCONFIGURED},
    "email_run": {"ok": False, "spoken": _SPOKEN_SMS_UNCONFIGURED},
    "handover": {"sms": "blocked:us_registration"},
    "browser": {"ok": False, "spoken": _SPOKEN_NOT_ALLOWED},
}
SENT = {
    "in_call": {"ok": True, "spoken": _SPOKEN_SMS_SENT},
    "email_run": {"ok": True, "spoken": "Text message sent."},
    "handover": {"sms": "sent"},
    "browser": {"ok": True, "spoken": _SPOKEN_SMS_SENT},
}


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    # Browser conversations text only when the carrier is configured.
    monkeypatch.setattr(settings, "twilio_account_sid", "ACtest")
    monkeypatch.setattr(settings, "twilio_auth_token", "test-secret")


async def _post(client, path: str, payload: dict) -> dict:
    raw = json.dumps(payload).encode()
    resp = await client.post(
        path,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hail-Signature": hmac_signing.sign(raw, SECRET),
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _credit(org) -> AccountCredit:
    return AccountCredit(
        organization_id=org,
        kind="credit",
        channel="credit",
        amount_cents=10_000,
        source="test",
        ref="test",
    )


async def _number(
    s, org, *, registered: bool, capabilities=("voice", "sms"), e164=OWN_NUMBER
):
    number = PhoneNumber(
        organization_id=org,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=list(capabilities),
        provider="twilio",
        provider_resource_id=f"PN_{e164}",
        provisioning_state="active",
    )
    s.add(number)
    await s.commit()
    if registered:
        await approve_us_sms(s, org)
        await s.commit()
    return number


async def _in_call(s, org, to, *, registered, body="hi"):
    """An outbound call to ``to`` from a voice-only number. The workspace has
    no text number unless ``registered``."""
    if registered:
        await _number(s, org, registered=True)
    voice = await _number(
        s, org, registered=False, capabilities=("voice",), e164=VOICE_NUMBER
    )
    call = Call(
        organization_id=org,
        from_number_id=voice.id,
        from_e164=voice.e164,
        to_e164=to,
        status="in_progress",
        voice_config={},
        metadata_={},
    )
    s.add(call)
    await s.commit()
    payload = {
        "call_id": str(call.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "body": body,
    }
    return lambda client: _post(client, "/internal/agent/send-sms", payload)


async def _email_run(s, org, to, *, registered, body="hi"):
    """An email run whose member Ada has the phone ``to``. No text number
    unless ``registered``."""
    if registered:
        await _number(s, org, registered=True)
    s.add(_credit(org))
    agent = Agent(organization_id=org, name="Inbox", system_prompt="Help.")
    s.add(agent)
    await s.flush()
    domain = EmailDomain(
        organization_id=org,
        kind="hail_mail",
        domain=f"inbox-{org.hex[:8]}+acme@mail.hail.so",
        local_prefix_workspace=f"inbox-{org.hex[:8]}",
        local_prefix_name="acme",
        verification_status="verified",
        provider="ses",
        verified_at=NOW,
        email_agent_id=agent.id,
        email_agent_scope="members",
    )
    s.add(domain)
    await s.flush()
    uid = uuid.uuid4()
    s.add(
        User(
            id=uid,
            name="Ada Lovelace",
            email=f"ada-{uid.hex[:8]}@example.com",
            email_verified=True,
            created_at=NOW,
            phone_number=to,
        )
    )
    s.add(
        OrganizationMember(
            id=uuid.uuid4(),
            user_id=uid,
            organization_id=org,
            role="member",
            created_at=NOW,
        )
    )
    inbound = Email(
        organization_id=org,
        email_domain_id=domain.id,
        email_domain_kind="hail_mail",
        direction="inbound",
        from_address=f"ada-{uid.hex[:8]}@example.com",
        to_addresses=[domain.domain],
        subject="Question",
        body_text="Can you text me?",
        status="received",
        message_id=f"<{uid.hex}@example.com>",
        dmarc_verdict="PASS",
        from_verified=True,
        agent_id=agent.id,
        agent_reply_state="processing",
    )
    s.add(inbound)
    await s.commit()
    payload = {
        "inbound_email_id": str(inbound.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "recipient_name": "Ada Lovelace",
        "body": body,
    }
    return lambda client: _post(client, "/internal/agent/email-run/send-sms", payload)


async def _handover(
    s, org, to, *, registered, agent_name="Desk", capabilities=("voice", "sms")
):
    """A call whose agent hands over to the contact Sam at ``to``, from the
    workspace's number (unregistered unless ``registered``)."""
    number = await _number(s, org, registered=registered, capabilities=capabilities)
    agent = Agent(organization_id=org, name=agent_name, system_prompt="Help.")
    contact = Contact(organization_id=org, name="Sam", phone_e164=to)
    s.add_all([agent, contact])
    await s.flush()
    s.add(
        AgentHandoverContact(
            agent_id=agent.id, contact_id=contact.id, note="Billing", position=0
        )
    )
    call = Call(
        organization_id=org,
        from_number_id=number.id,
        from_e164=number.e164,
        to_e164=COUNTERPART,
        status="in_progress",
        agent_id=agent.id,
        provider="twilio",
        voice_config={},
    )
    s.add(call)
    await s.commit()
    payload = {
        "tool_invocation_id": str(uuid.uuid4()),
        "call_id": str(call.id),
        "contact_id": str(contact.id),
        "reason": "a leak",
    }
    return lambda client: _post(client, "/internal/agent/handover-sms", payload)


async def _browser(s, org, to, *, registered, demo=False, body="hi"):
    """A console browser conversation texting ``to`` from the workspace's own
    number (unregistered unless ``registered``)."""
    number = await _number(s, org, registered=registered)
    s.add(_credit(org))
    call = Call(
        organization_id=org,
        transport="browser",
        provider="browser",
        direction="inbound",
        status="in_progress",
        max_duration_seconds=300,
        voice_config={},
        metadata_={
            "browser_trial": demo,
            "browser_contacts": {"sms": to},
            "browser_sms_number_id": str(number.id),
        },
    )
    s.add(call)
    await s.commit()
    payload = {
        "call_id": str(call.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "body": body,
    }
    return lambda client: _post(client, "/internal/agent/send-sms", payload)


SETUP = {
    "in_call": _in_call,
    "email_run": _email_run,
    "handover": _handover,
    "browser": _browser,
}


async def _outbound(s, org) -> list[Sms]:
    return (
        (
            await s.execute(
                select(Sms).where(
                    Sms.organization_id == org,
                    Sms.direction == "outbound",
                    Sms.metadata_.has_key("tool_invocation_id"),
                )
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize(
    "case",
    [
        "not_verified_phone",
        "pending_phone",
        "other_workspace_phone",
        "cap_used_25",
        "feature_off",
    ],
)
async def test_agent_trial_refused(
    client, async_session, sms_mock, monkeypatch, site, case
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    to = PHONE
    if case == "not_verified_phone":
        await verify_trial_phone(async_session, org, PHONE)
        to = OTHER_PHONE
    elif case == "pending_phone":
        await verify_trial_phone(async_session, org, PHONE, status="pending")
    elif case == "other_workspace_phone":
        await verify_trial_phone(async_session, uuid.uuid4(), PHONE)
    elif case == "cap_used_25":
        await verify_trial_phone(async_session, org, PHONE)
        await seed_trial_texts(async_session, org, 25)
    elif case == "feature_off":
        await verify_trial_phone(async_session, org, PHONE)
        await set_sms_trial(async_session, ready=False)
    send = await SETUP[site](async_session, org, to, registered=False)

    assert await send(client) == REFUSED[site]
    sms_mock.send_sms.assert_not_awaited()
    assert await _outbound(async_session, org) == []
    if site == "browser":
        # Nothing commits on a refusal: the request session's rollback drops
        # the test-text reservation, so it does not use one of the three.
        await async_session.rollback()
        call = (
            await async_session.execute(select(Call).where(Call.organization_id == org))
        ).scalar_one()
        assert "browser_actions" not in call.metadata_


@pytest.mark.parametrize("site", SITES)
async def test_agent_trial_sent_with_prefix_and_footer(
    client, async_session, sms_mock, monkeypatch, site
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await SETUP[site](async_session, org, PHONE, registered=False)

    assert await send(client) == SENT[site]
    sent = sms_mock.send_sms.await_args.kwargs
    assert sent["from_e164"] == TRIAL_E164 and sent["to_e164"] == PHONE
    words = (
        handover_sms_text("Desk", COUNTERPART, "a leak") if site == "handover" else "hi"
    )
    assert sent["body"] == TRIAL_PREFIX + words + TRIAL_FOOTER
    [row] = await _outbound(async_session, org)
    assert row.from_e164 == TRIAL_E164 and row.to_e164 == PHONE
    assert row.body == TRIAL_PREFIX + words + TRIAL_FOOTER
    assert row.metadata_[SMS_TRIAL_META_KEY] is True
    # Trial texts are free.
    usage = select(UsageEvent).where(UsageEvent.channel == "sms")
    assert (await async_session.scalars(usage)).all() == []


async def _spend_credits(s, org, site) -> None:
    """The workspace has no credits; its plan still covers calls and emails,
    not US texts."""
    await s.execute(delete(AccountCredit).where(AccountCredit.organization_id == org))
    if site in ("in_call", "handover"):
        await s.execute(
            update(Call)
            .where(Call.organization_id == org)
            .values(metadata_={CALL_META_BILLED: True})
        )
    await s.commit()


@pytest.fixture
def _plan_without_us_texts(monkeypatch):
    async def covers(_db, _org, use, *, country=None, now=None):
        return use != "text"

    monkeypatch.setattr("hailhq.core.billing.plan_covers", covers)


@pytest.mark.parametrize("site", SITES)
async def test_agent_trial_needs_no_credits(
    client, async_session, sms_mock, _plan_without_us_texts, site
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await SETUP[site](async_session, org, PHONE, registered=False)
    await _spend_credits(async_session, org, site)

    assert await send(client) == SENT[site]
    assert sms_mock.send_sms.await_args.kwargs["from_e164"] == TRIAL_E164


@pytest.mark.parametrize("to", [PHONE, OTHER_PHONE])
@pytest.mark.parametrize("site", SITES)
async def test_agent_text_from_own_number_still_needs_credits(
    client, async_session, sms_mock, _plan_without_us_texts, site, to
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await SETUP[site](async_session, org, to, registered=True)
    await _spend_credits(async_session, org, site)

    assert await send(client) == (
        {"sms": "blocked:insufficient_funds"}
        if site == "handover"
        else {"ok": False, "spoken": _SPOKEN_NOT_ALLOWED}
    )
    sms_mock.send_sms.assert_not_awaited()
    assert await _outbound(async_session, org) == []


@pytest.mark.parametrize("site", SITES)
async def test_no_credits_and_no_trial_texts_left_skips_the_intent_check(
    client, async_session, sms_mock, monkeypatch, _plan_without_us_texts, site
):
    """Refused for the missing credits, before the model reads the text."""
    intent = AsyncMock(side_effect=AssertionError("the model was asked"))
    monkeypatch.setattr(
        "hailhq.api.routes.internal.agent.check_send_intent_released", intent
    )
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    await seed_trial_texts(async_session, org, 25)
    send = await SETUP[site](async_session, org, PHONE, registered=False)
    await _spend_credits(async_session, org, site)

    assert await send(client) == (
        {"sms": "blocked:insufficient_funds"}
        if site == "handover"
        else {"ok": False, "spoken": _SPOKEN_NOT_ALLOWED}
    )
    intent.assert_not_awaited()
    sms_mock.send_sms.assert_not_awaited()


async def test_browser_text_over_the_trial_texts_left_is_refused(
    client, async_session, sms_mock
):
    """70 characters outside the GSM alphabet, wrapped, need two segments."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    await seed_trial_texts(async_session, org, 24)
    send = await _browser(async_session, org, PHONE, registered=False, body="ж" * 70)

    room = 70 - len(TRIAL_PREFIX) - len(TRIAL_FOOTER)
    assert await send(client) == {
        "ok": False,
        "spoken": f"Keep this text to {room} characters. Nothing was sent.",
    }
    sms_mock.send_sms.assert_not_awaited()
    assert await _outbound(async_session, org) == []


@pytest.mark.parametrize("site", SITES)
async def test_agent_registered_number_preferred(
    client, async_session, sms_mock, monkeypatch, site
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await SETUP[site](async_session, org, PHONE, registered=True)

    assert await send(client) == SENT[site]
    sent = sms_mock.send_sms.await_args.kwargs
    assert sent["from_e164"] == OWN_NUMBER
    assert not sent["body"].startswith(TRIAL_PREFIX)
    [row] = await _outbound(async_session, org)
    assert SMS_TRIAL_META_KEY not in row.metadata_


@pytest.mark.parametrize("site", ["in_call", "email_run"])
async def test_long_body_refused(client, async_session, sms_mock, monkeypatch, site):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await SETUP[site](
        async_session, org, PHONE, registered=False, body="x" * SMS_MAX_BODY_CHARS
    )

    assert await send(client) == {
        "ok": False,
        "spoken": f"Keep this text to {MAX_TRIAL_CHARS} characters. "
        "Nothing was sent.",
    }
    sms_mock.send_sms.assert_not_awaited()
    assert await _outbound(async_session, org) == []


async def test_in_call_unregistered_number_uses_trial_and_keeps_the_bind_audit(
    client, async_session, sms_mock, monkeypatch
):
    """The agent's free, unregistered number is bound to it as on any send,
    and the bind is audited with that number, not the trial number."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    number = await _number(async_session, org, registered=False)
    agent = Agent(organization_id=org, name="Desk", system_prompt="Help.")
    async_session.add(agent)
    await async_session.flush()
    voice = await _number(
        async_session, org, registered=False, capabilities=("voice",), e164=VOICE_NUMBER
    )
    call = Call(
        organization_id=org,
        from_number_id=voice.id,
        from_e164=voice.e164,
        to_e164=PHONE,
        status="in_progress",
        agent_id=agent.id,
        voice_config={},
        metadata_={},
    )
    async_session.add(call)
    await async_session.commit()
    data = await _post(
        client,
        "/internal/agent/send-sms",
        {
            "call_id": str(call.id),
            "tool_invocation_id": str(uuid.uuid4()),
            "body": "hi",
        },
    )

    assert data == SENT["in_call"]
    assert sms_mock.send_sms.await_args.kwargs["from_e164"] == TRIAL_E164
    await async_session.refresh(number)
    assert number.sms_agent_id == agent.id
    route = (
        await async_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org, AuditLog.action == "number.route"
            )
        )
    ).scalar_one()
    assert route.resource_id == number.id
    assert route.payload["e164"] == OWN_NUMBER


async def test_in_call_unregistered_number_refused_keeps_todays_block(
    client, async_session, sms_mock, monkeypatch
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    await _number(async_session, org, registered=False)
    send = await _in_call(async_session, org, OTHER_PHONE, registered=False)

    assert await send(client) == {"ok": False, "spoken": _SPOKEN_NOT_ALLOWED}
    sms_mock.send_sms.assert_not_awaited()
    audit = (
        await async_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org,
                AuditLog.action == "agent.sms.blocked",
            )
        )
    ).scalar_one()
    assert audit.payload["reason"] == BLOCK_MESSAGE


async def test_handover_long_notice_keeps_footer(
    client, async_session, sms_mock, monkeypatch
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await _handover(
        async_session, org, PHONE, registered=False, agent_name="A" * 450
    )

    assert await send(client) == {"sms": "sent"}
    [row] = await _outbound(async_session, org)
    assert len(row.body) == SMS_MAX_BODY_CHARS
    assert row.body.startswith(TRIAL_PREFIX + "A" * 10)
    assert row.body.endswith(TRIAL_FOOTER)


async def test_handover_voice_only_number_texts_the_verified_phone(
    client, async_session, sms_mock, monkeypatch
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await _handover(
        async_session, org, PHONE, registered=False, capabilities=("voice",)
    )

    assert await send(client) == {"sms": "sent"}
    assert sms_mock.send_sms.await_args.kwargs["from_e164"] == TRIAL_E164


async def test_handover_number_that_cannot_reach_texts_the_verified_phone(
    client, async_session, sms_mock, monkeypatch
):
    """The number on the call cannot text the contact's country: the trial
    number sends the notice to the verified phone, like a voice-only number."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await _handover(async_session, org, PHONE, registered=False)
    number = (
        await async_session.execute(
            select(PhoneNumber).where(PhoneNumber.e164 == OWN_NUMBER)
        )
    ).scalar_one()
    number.country_code = "AT"  # an Austrian number cannot text the US
    await async_session.commit()

    assert await send(client) == {"sms": "sent"}
    assert sms_mock.send_sms.await_args.kwargs["from_e164"] == TRIAL_E164


@pytest.mark.parametrize("case", ["not_verified_phone", "cap_used_25", "feature_off"])
async def test_handover_voice_only_number_still_skips_other_contacts(
    client, async_session, sms_mock, monkeypatch, case
):
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    async_session.add(Organization(id=org, origin="agent"))
    await async_session.commit()
    await verify_trial_phone(async_session, org, PHONE)
    to = OTHER_PHONE if case == "not_verified_phone" else PHONE
    if case == "cap_used_25":
        await seed_trial_texts(async_session, org, 25)
    if case == "feature_off":
        await set_sms_trial(async_session, ready=False)
    send = await _handover(
        async_session, org, to, registered=False, capabilities=("voice",)
    )

    assert await send(client) == {"sms": "skipped:number_cannot_text"}
    sms_mock.send_sms.assert_not_awaited()
    if case != "cap_used_25":
        # Returned before the gates: the send caps logged nothing.
        logs = (
            (
                await async_session.execute(
                    select(AgentSendLog).where(AgentSendLog.organization_id == org)
                )
            )
            .scalars()
            .all()
        )
        assert logs == []


async def test_browser_demo_call_never_uses_trial(
    client, async_session, sms_mock, monkeypatch
):
    """The hail.so demo keeps its own sender rules."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    send = await _browser(async_session, org, PHONE, registered=False, demo=True)

    assert await send(client) == {"ok": False, "spoken": _SPOKEN_NOT_ALLOWED}
    sms_mock.send_sms.assert_not_awaited()


async def _reply_setup(s, org, sender: str, *, funded: bool = True):
    """A US number on no texting registration whose texts an agent answers,
    and one inbound text from ``sender`` to it. ``funded``: the workspace has
    credit."""
    if funded:
        s.add(_credit(org))
    agent = Agent(organization_id=org, name="Front desk", system_prompt="Help.")
    s.add(agent)
    await s.flush()
    s.add(
        PhoneNumber(
            organization_id=org,
            e164=OWN_NUMBER,
            country_code="US",
            number_type="local",
            capabilities=["voice", "sms"],
            provider="twilio",
            provisioning_state="active",
            provider_resource_id="PN_own",
            sms_agent_id=agent.id,
        )
    )
    await s.commit()
    inbound = await ingest_inbound_sms(
        s,
        from_e164=sender,
        to_e164=OWN_NUMBER,
        body="Can I book?",
        provider_message_sid=f"SM-in-{sender}",
        opt_out_type=None,
        carrier="twilio",
    )
    await s.commit()
    return inbound


async def test_reply_sms_to_the_verified_trial_phone_is_a_trial_text(
    client, async_session, sms_mock
):
    """The owner texts the agent from the workspace's verified trial phone
    before the number's US texting registration is approved: the reply goes
    out as a trial text from Hail's trial number, free, once."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    inbound = await _reply_setup(async_session, org, PHONE)

    payload = {"sms_id": str(inbound.sms_id), "body": "Yes."}
    data = await _post(client, "/internal/agent/reply-sms", payload)
    assert data["ok"] is True and data["state"] == "done"
    sent = sms_mock.send_sms.await_args.kwargs
    assert sent["from_e164"] == TRIAL_E164 and sent["to_e164"] == PHONE
    assert sent["body"] == TRIAL_PREFIX + "Yes." + TRIAL_FOOTER
    row = await async_session.get(Sms, uuid.UUID(data["reply_id"]))
    assert row.from_e164 == TRIAL_E164 and row.to_e164 == PHONE
    assert row.metadata_[SMS_TRIAL_META_KEY] is True
    assert row.metadata_["reply_to_sms_id"] == str(inbound.sms_id)
    usage = select(UsageEvent).where(UsageEvent.channel == "sms")
    assert (await async_session.scalars(usage)).all() == []

    # A retry of the same reply finds it and sends nothing more.
    again = await _post(client, "/internal/agent/reply-sms", payload)
    assert again == {**data, "reply_id": data["reply_id"]}
    assert sms_mock.send_sms.await_count == 1


@pytest.mark.parametrize("case", ["other_phone", "not_ready", "none_left"])
async def test_reply_sms_keeps_the_block_without_a_trial_text(
    client, async_session, sms_mock, case
):
    """Any phone but the verified trial phone, no ready trial number, or no
    trial texts left: the reply stays blocked until registration."""
    await seed_sms_trial(async_session, ready=case != "not_ready")
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    if case == "none_left":
        await seed_trial_texts(async_session, org, SMS_TRIAL_LIMIT)
    sender = OTHER_PHONE if case == "other_phone" else PHONE
    inbound = await _reply_setup(async_session, org, sender)

    data = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(inbound.sms_id), "body": "Yes."},
    )
    assert data["ok"] is False and data["state"] == "skipped"
    assert data["reason"] == "sms_registration"
    sms_mock.send_sms.assert_not_awaited()


async def test_reply_sms_trial_text_needs_no_funds(client, async_session, sms_mock):
    """Trial texts need no credits or plan: a workspace with no credit still
    answers its verified trial phone, and the text worker claims that text.
    Any other phone is skipped for funds before the model runs."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    inbound = await _reply_setup(async_session, org, PHONE, funded=False)
    other = await ingest_inbound_sms(
        async_session,
        from_e164=OTHER_PHONE,
        to_e164=OWN_NUMBER,
        body="Hello?",
        provider_message_sid="SM-in-other",
        opt_out_type=None,
        carrier="twilio",
    )
    await async_session.commit()

    claimed = await text_agent.claim_pending_reply(async_session)
    assert claimed is not None and claimed.sms.id == inbound.sms_id
    assert await text_agent.claim_pending_reply(async_session) is None
    skipped = await async_session.get(Sms, other.sms_id)
    await async_session.refresh(skipped)
    assert skipped.metadata_["skipped_reason"] == "insufficient_funds"

    data = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(inbound.sms_id), "body": "Yes."},
    )
    assert data["ok"] is True and data["state"] == "done"
    assert sms_mock.send_sms.await_args.kwargs["from_e164"] == TRIAL_E164

    refused = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(other.sms_id), "body": "Yes."},
    )
    assert refused["reason"] == "insufficient_funds"
    assert sms_mock.send_sms.await_count == 1


@pytest.mark.parametrize(
    "earlier", ["refused", "refused_other_phone", "answered", "refused_while_funded"]
)
async def test_unfunded_trial_claims_stop_at_the_trial_limit(async_session, earlier):
    """A refused reply uses no trial text, so claims that got no reply count
    too: after as many of them from the trial phone as the trial allows, an
    unfunded workspace's next text is skipped before the model runs. Claims
    the agent answered (a paid reply while the workspace had funds) use no
    trial text and do not count."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    # refused_other_phone: the earlier claims came from a phone verified
    # before this one. The trial is per workspace, so they still count.
    earlier_phone = OTHER_PHONE if earlier == "refused_other_phone" else PHONE
    first = await _reply_setup(async_session, org, earlier_phone, funded=False)
    ids = [first.sms_id]
    for i in range(SMS_TRIAL_LIMIT - 1):
        row = await ingest_inbound_sms(
            async_session,
            from_e164=earlier_phone,
            to_e164=OWN_NUMBER,
            body="Again?",
            provider_message_sid=f"SM-again-{i}",
            opt_out_type=None,
            carrier="twilio",
        )
        ids.append(row.sms_id)
    # A refused claim made for a trial text is stamped. An answered claim (a
    # paid reply) and a claim refused while the workspace had funds are not.
    await async_session.execute(
        update(Sms)
        .where(Sms.id.in_(ids))
        .values(
            agent_reply_state="done" if earlier == "answered" else "skipped",
            agent_reply_attempts=1,
            metadata_=(
                {text_agent.TRIAL_CLAIM_META_KEY: True}
                if earlier.startswith("refused") and earlier != "refused_while_funded"
                else {}
            ),
        )
    )
    await async_session.commit()
    last = await ingest_inbound_sms(
        async_session,
        from_e164=PHONE,
        to_e164=OWN_NUMBER,
        body="One more?",
        provider_message_sid="SM-last",
        opt_out_type=None,
        carrier="twilio",
    )
    await async_session.commit()

    claimed = await text_agent.claim_pending_reply(async_session)
    if earlier in ("answered", "refused_while_funded"):
        assert claimed is not None and claimed.sms.id == last.sms_id
        return
    assert claimed is None
    row = await async_session.get(Sms, last.sms_id)
    await async_session.refresh(row)
    assert row.metadata_["skipped_reason"] == "insufficient_funds"


@pytest.mark.parametrize("funded", [True, False])
async def test_trial_reply_is_skipped_while_texts_are_suspended(async_session, funded):
    """A free trial reply is a text too: while the workspace's texts are
    suspended it is skipped before the model runs, like a paid reply, whether
    the trial or the workspace's credit would pay for it."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    inbound = await _reply_setup(async_session, org, PHONE, funded=funded)
    async_session.add(ChannelSuspension(organization_id=org, channel="sms", reason="x"))
    await async_session.commit()

    assert await text_agent.claim_pending_reply(async_session) is None
    row = await async_session.get(Sms, inbound.sms_id)
    await async_session.refresh(row)
    assert row.agent_reply_state == "skipped"
    assert row.metadata_["skipped_reason"] == text_agent.SEND_BLOCKED_SKIP
    assert text_agent.TRIAL_CLAIM_META_KEY not in row.metadata_


async def test_unfunded_trial_claim_retry_does_not_count_itself(async_session):
    """A text claimed for a trial reply and put back after a model error is
    claimed again with one trial text left: its own earlier claim does not
    use up that last text."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    await seed_trial_texts(async_session, org, SMS_TRIAL_LIMIT - 1)
    inbound = await _reply_setup(async_session, org, PHONE, funded=False)

    claimed = await text_agent.claim_pending_reply(async_session)
    assert claimed is not None and claimed.sms.id == inbound.sms_id
    await async_session.execute(
        update(Sms)
        .where(Sms.id == inbound.sms_id)
        .values(agent_reply_state="pending", agent_reply_available_at=None)
    )
    await async_session.commit()

    again = await text_agent.claim_pending_reply(async_session)
    assert again is not None and again.sms.id == inbound.sms_id


async def test_unfunded_trial_claims_through_the_worker_stop_at_the_limit(
    async_session,
):
    """Each claim made for a trial text is marked on the text and stays
    marked after it is settled: after as many refused ones as the trial
    allows, the next text from the trial phone is skipped."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    first = await _reply_setup(async_session, org, PHONE, funded=False)
    ids = [first.sms_id]
    for i in range(SMS_TRIAL_LIMIT):
        row = await ingest_inbound_sms(
            async_session,
            from_e164=PHONE,
            to_e164=OWN_NUMBER,
            body="Again?",
            provider_message_sid=f"SM-worker-{i}",
            opt_out_type=None,
            carrier="twilio",
        )
        ids.append(row.sms_id)
    await async_session.commit()

    # Texts written in one transaction share a time, so the claim order
    # among them is not fixed.
    claimed_ids = set()
    for _ in range(SMS_TRIAL_LIMIT):
        claimed = await text_agent.claim_pending_reply(async_session)
        assert claimed is not None
        claimed_ids.add(claimed.sms.id)
        await text_agent.finish_reply(
            async_session,
            claimed.sms,
            "skipped",
            attempt=claimed.attempt,
            reason="sms_registration",
        )
        row = await async_session.get(Sms, claimed.sms.id)
        await async_session.refresh(row)
        assert row.metadata_[text_agent.TRIAL_CLAIM_META_KEY] is True

    assert await text_agent.claim_pending_reply(async_session) is None
    (left,) = set(ids) - claimed_ids
    last = await async_session.get(Sms, left)
    await async_session.refresh(last)
    assert last.metadata_["skipped_reason"] == "insufficient_funds"


async def test_unfunded_trial_claims_stop_after_the_limit_even_when_answered(
    async_session,
):
    """Trial claims whose reply failed at the carrier after it was sent use
    no trial text, so they count by themselves: an unfunded workspace runs
    the model for at most as many trial claims as the trial allows."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    first = await _reply_setup(async_session, org, PHONE, funded=False)
    ids = [first.sms_id]
    for i in range(SMS_TRIAL_LIMIT - 1):
        row = await ingest_inbound_sms(
            async_session,
            from_e164=PHONE,
            to_e164=OWN_NUMBER,
            body="Again?",
            provider_message_sid=f"SM-done-{i}",
            opt_out_type=None,
            carrier="twilio",
        )
        ids.append(row.sms_id)
    await async_session.execute(
        update(Sms)
        .where(Sms.id.in_(ids))
        .values(
            agent_reply_state="done",
            agent_reply_attempts=1,
            metadata_={text_agent.TRIAL_CLAIM_META_KEY: True},
        )
    )
    await async_session.commit()
    last = await ingest_inbound_sms(
        async_session,
        from_e164=PHONE,
        to_e164=OWN_NUMBER,
        body="One more?",
        provider_message_sid="SM-done-last",
        opt_out_type=None,
        carrier="twilio",
    )
    await async_session.commit()

    assert await text_agent.claim_pending_reply(async_session) is None
    row = await async_session.get(Sms, last.sms_id)
    await async_session.refresh(row)
    assert row.metadata_["skipped_reason"] == "insufficient_funds"


async def test_reply_sms_from_a_registered_number_still_needs_funds(
    client, async_session, sms_mock
):
    """Once the number can text the phone, the reply is a paid text: a
    workspace with no credit skips it, also for the verified trial phone,
    and the text worker skips it before the model runs."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    inbound = await _reply_setup(async_session, org, PHONE, funded=False)
    await approve_us_sms(async_session, org)

    assert await text_agent.claim_pending_reply(async_session) is None
    skipped = await async_session.get(Sms, inbound.sms_id)
    await async_session.refresh(skipped)
    assert skipped.metadata_["skipped_reason"] == "insufficient_funds"

    data = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(inbound.sms_id), "body": "Yes."},
    )
    assert data["reason"] == "insufficient_funds"
    sms_mock.send_sms.assert_not_awaited()


async def test_reply_sms_full_length_trial_reply_is_not_cut(
    client, async_session, sms_mock
):
    """With trial texts left, a reply at the reply length limit goes out
    whole: the trial prefix and footer take none of its characters."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    inbound = await _reply_setup(async_session, org, PHONE)

    words = "x" * SMS_MAX_BODY_CHARS
    data = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(inbound.sms_id), "body": words},
    )
    assert data["ok"] is True and data["state"] == "done"
    body = sms_mock.send_sms.await_args.kwargs["body"]
    assert body == TRIAL_PREFIX + words + TRIAL_FOOTER


async def test_reply_sms_trial_text_longer_than_texts_left_is_cut(
    client, async_session, sms_mock
):
    """The model cannot shorten a reply it already wrote: one longer than
    the trial texts left goes out cut to fit, footer kept, not dropped."""
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    await seed_trial_texts(async_session, org, SMS_TRIAL_LIMIT - 1)
    inbound = await _reply_setup(async_session, org, PHONE)

    data = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(inbound.sms_id), "body": "Yes. " * 60},
    )
    assert data["ok"] is True and data["state"] == "done"
    body = sms_mock.send_sms.await_args.kwargs["body"]
    assert body.startswith(TRIAL_PREFIX + "Yes.") and body.endswith(TRIAL_FOOTER)
    row = await async_session.get(Sms, uuid.UUID(data["reply_id"]))
    assert row.segment_count == 1


@pytest.mark.parametrize("case", ["not_verified_phone", "feature_off"])
async def test_handover_blocked_notice_skips_trial_work_for_other_contacts(
    client, async_session, sms_mock, monkeypatch, case
):
    """A US registration block on a contact that is not the verified trial
    phone answers before the notice text is built or a trial is claimed."""
    from hailhq.api.routes.internal import agent as agent_routes

    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, PHONE)
    to = OTHER_PHONE if case == "not_verified_phone" else PHONE
    if case == "feature_off":
        await set_sms_trial(async_session, ready=False)
    calls: list[str] = []
    real_claim = agent_routes.claim_trial_send
    real_text = agent_routes._notice_text

    async def claim_spy(*args, **kwargs):
        calls.append("claim")
        return await real_claim(*args, **kwargs)

    async def text_spy(*args, **kwargs):
        calls.append("text")
        return await real_text(*args, **kwargs)

    monkeypatch.setattr(agent_routes, "claim_trial_send", claim_spy)
    monkeypatch.setattr(agent_routes, "_notice_text", text_spy)
    send = await _handover(async_session, org, to, registered=False)

    assert await send(client) == {"sms": "blocked:us_registration"}
    assert calls == []
    sms_mock.send_sms.assert_not_awaited()


# A UK mobile a US number cannot text; Hail's sender name can.
UK_PHONE = "+447400123456"


@pytest.mark.parametrize("trial_phone", [True, False])
async def test_reply_sms_abroad_uses_a_trial_text(
    client, async_session, sms_mock, monkeypatch, trial_phone
):
    """The number cannot text the sender's country: the workspace's own
    verified trial phone still gets the reply, as a trial text, and the text
    worker claims it. Any other phone is skipped before the model runs."""
    monkeypatch.setattr("hailhq.core.sms_trial.sms_route_configured", lambda _: True)
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, UK_PHONE if trial_phone else PHONE)
    inbound = await _reply_setup(async_session, org, UK_PHONE, funded=False)

    claimed = await text_agent.claim_pending_reply(async_session)
    assert (claimed is not None) is trial_phone

    data = await _post(
        client,
        "/internal/agent/reply-sms",
        {"sms_id": str(inbound.sms_id), "body": "Yes."},
    )
    if not trial_phone:
        assert data["reason"] == text_agent.NUMBER_CANNOT_REACH_SKIP
        sms_mock.send_sms.assert_not_awaited()
        return
    assert data["ok"] is True, data
    sent = sms_mock.send_sms.await_args.kwargs
    assert (sent["from_e164"], sent["to_e164"]) == ("HAIL", UK_PHONE)
    assert sent["body"] == TRIAL_PREFIX + "Yes." + TRIAL_FOOTER
    row = await async_session.get(Sms, uuid.UUID(data["reply_id"]))
    assert row.from_number_id is None and row.metadata_[SMS_TRIAL_META_KEY] is True


async def test_failed_replies_in_a_dear_country_do_not_end_the_trial(
    async_session, monkeypatch
):
    """The cost limit leaves two texts to this phone. Two replies that never
    went out use none of them, so the next text is still answered."""
    monkeypatch.setattr("hailhq.core.sms_trial.sms_route_configured", lambda _: True)
    monkeypatch.setattr(
        "hailhq.core.sms_trial.segment_cost_micros", lambda *_: 1_000_000
    )
    await seed_sms_trial(async_session)
    org = uuid.uuid4()
    await verify_trial_phone(async_session, org, UK_PHONE)
    await _reply_setup(async_session, org, UK_PHONE, funded=False)
    for i in range(2):
        await ingest_inbound_sms(
            async_session,
            from_e164=UK_PHONE,
            to_e164=OWN_NUMBER,
            body="Again?",
            provider_message_sid=f"SM-dear-{i}",
            opt_out_type=None,
            carrier="twilio",
        )
    await async_session.commit()

    for _ in range(2):
        claimed = await text_agent.claim_pending_reply(async_session)
        assert claimed is not None
        await text_agent.finish_reply(
            async_session, claimed.sms, "failed", attempt=claimed.attempt
        )
    assert await text_agent.claim_pending_reply(async_session) is not None
