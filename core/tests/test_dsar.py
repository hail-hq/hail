"""Tests for DSAR (Data Subject Access Request) tooling.

Covers: lookup finds matching calls/emails/suppressions across channels;
delete clears content but preserves suppression + audit rows; export
returns a JSON-able structure.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from hailhq.core.dsar import (
    delete_recipient_data,
    export_recipient_data,
    lookup_recipient,
)
from hailhq.core.models import (
    AuditLog,
    Call,
    CallEvent,
    Contact,
    Email,
    PhoneNumber,
    Sms,
    SmsEvent,
    Suppression,
    User,
    WebhookDelivery,
    WebhookSubscription,
    WelcomeCall,
)
import pytest
from hailhq.core import dsar
from hailhq.core.retention import delete_call_words
from hailhq.core.testing.fixtures import seed_member
from sqlalchemy import null, select, text, update
from sqlalchemy.exc import DBAPIError

PHONE = "+14155551234"
EMAIL_ADDR = "alice@example.com"


async def _make_call(session, organization_id, *, to_e164=PHONE) -> Call:
    pn = PhoneNumber(
        organization_id=organization_id,
        e164=f"+1415555{uuid.uuid4().int % 10000:04d}",
        country_code="US",
        number_type="local",
        provider="twilio",
        provider_resource_id=f"PN-{uuid.uuid4()}",
        provisioning_state="active",
    )
    session.add(pn)
    await session.flush()

    call = Call(
        organization_id=organization_id,
        from_number_id=pn.id,
        from_e164=pn.e164,
        to_e164=to_e164,
        voice_config={"stt": "deepgram", "tts": "cartesia"},
        status="completed",
        end_reason="normal_hangup",
        transcript=[{"role": "user", "text": "hi"}],
    )
    session.add(call)
    await session.flush()
    return call


async def _make_sms(session, organization_id, *, to_e164=PHONE) -> Sms:
    pn = PhoneNumber(
        organization_id=organization_id,
        e164=f"+1415666{uuid.uuid4().int % 10000:04d}",
        country_code="US",
        number_type="local",
        provider="twilio",
        provider_resource_id=f"PN-{uuid.uuid4()}",
        provisioning_state="active",
    )
    session.add(pn)
    await session.flush()

    sms = Sms(
        organization_id=organization_id,
        from_number_id=pn.id,
        from_e164=pn.e164,
        to_e164=to_e164,
        direction="outbound",
        status="sent",
        body="your order shipped",
    )
    session.add(sms)
    await session.flush()
    return sms


async def _make_email(session, organization_id, *, to=None, cc=None, bcc=None) -> Email:
    email = Email(
        organization_id=organization_id,
        direction="inbound",
        from_address="bob@example.com",
        to_addresses=to or [EMAIL_ADDR],
        cc_addresses=cc,
        bcc_addresses=bcc,
        subject="hi",
        body_text="hello there",
        body_html="<p>hello there</p>",
        status="received",
        provider="ses",
        raw_s3_key="raw/abc123",
    )
    session.add(email)
    await session.flush()
    return email


async def test_lookup_recipient_finds_calls_and_emails_two_channels(async_session):
    org_id = uuid.uuid4()
    call = await _make_call(async_session, org_id, to_e164=PHONE)
    email = await _make_email(async_session, org_id, to=[EMAIL_ADDR])
    await async_session.commit()

    call_record = await lookup_recipient(async_session, PHONE)
    assert [c.id for c in call_record.calls] == [call.id]
    assert call_record.emails == []

    email_record = await lookup_recipient(async_session, EMAIL_ADDR)
    assert [e.id for e in email_record.emails] == [email.id]
    assert email_record.calls == []


async def test_lookup_recipient_finds_sms(async_session):
    org_id = uuid.uuid4()
    await _make_sms(async_session, org_id)
    await _make_sms(async_session, org_id, to_e164="+14155559999")
    await async_session.commit()

    record = await lookup_recipient(async_session, PHONE)
    assert len(record.sms) == 1
    assert record.sms[0].to_e164 == PHONE


async def test_delete_recipient_data_scrubs_sms_body(async_session):
    org_id = uuid.uuid4()
    sms = await _make_sms(async_session, org_id)
    await async_session.commit()

    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.sms_scrubbed == 1

    await async_session.refresh(sms)
    assert sms.body == ""
    # Row shell (recipient linkage, status) survives — content-only scrub.
    assert sms.to_e164 == PHONE


async def test_export_recipient_data_includes_sms(async_session):
    org_id = uuid.uuid4()
    await _make_sms(async_session, org_id)
    await async_session.commit()

    export = await export_recipient_data(async_session, PHONE)
    assert len(export["sms"]) == 1
    assert export["sms"][0]["to_e164"] == PHONE
    json.dumps(export)  # JSON-able end to end


async def test_lookup_recipient_finds_email_in_cc_and_bcc(async_session):
    org_id = uuid.uuid4()
    cc_email = await _make_email(
        async_session, org_id, to=["someone-else@example.com"], cc=[EMAIL_ADDR]
    )
    await async_session.commit()

    record = await lookup_recipient(async_session, EMAIL_ADDR)
    assert [e.id for e in record.emails] == [cc_email.id]


async def test_lookup_recipient_finds_suppressions_and_audit_log(async_session):
    org_id = uuid.uuid4()
    sup = Suppression(
        organization_id=org_id,
        recipient=PHONE,
        channel="voice",
        reason="recipient_request",
        source="manual",
    )
    async_session.add(sup)
    audit = AuditLog(
        organization_id=org_id,
        action="call.create",
        resource_type="call",
        payload={"to": PHONE},
    )
    async_session.add(audit)
    await async_session.commit()

    record = await lookup_recipient(async_session, PHONE)
    assert [s.id for s in record.suppressions] == [sup.id]
    assert [a.id for a in record.audit_logs] == [audit.id]


async def test_lookup_recipient_matches_email_audit_log_array_payload(async_session):
    org_id = uuid.uuid4()
    audit = AuditLog(
        organization_id=org_id,
        action="email.create",
        resource_type="email",
        payload={"to": [EMAIL_ADDR, "other@example.com"]},
    )
    async_session.add(audit)
    await async_session.commit()

    record = await lookup_recipient(async_session, EMAIL_ADDR)
    assert [a.id for a in record.audit_logs] == [audit.id]


async def test_lookup_recipient_finds_audit_log_via_bcc(async_session):
    org_id = uuid.uuid4()
    audit = AuditLog(
        organization_id=org_id,
        action="email.create",
        resource_type="email",
        payload={
            "to": ["someone-else@example.com"],
            "cc": None,
            "bcc": [EMAIL_ADDR],
        },
    )
    async_session.add(audit)
    await async_session.commit()

    record = await lookup_recipient(async_session, EMAIL_ADDR)
    assert [a.id for a in record.audit_logs] == [audit.id]


async def test_lookup_recipient_finds_audit_log_with_mixed_case_bcc(async_session):
    """Task 5 made the Email-table match case-insensitive; the AuditLog
    match must have the same guarantee, or export_recipient_data silently
    omits audit rows for a mixed-case-addressed recipient."""
    org_id = uuid.uuid4()
    audit = AuditLog(
        organization_id=org_id,
        action="email.create",
        resource_type="email",
        payload={
            "to": ["someone-else@example.com"],
            "cc": None,
            "bcc": ["Alice@example.com"],
        },
    )
    async_session.add(audit)
    await async_session.commit()

    record = await lookup_recipient(async_session, "alice@example.com")
    assert [a.id for a in record.audit_logs] == [audit.id]


async def test_lookup_recipient_normalizes_email_case(async_session):
    org_id = uuid.uuid4()
    email = await _make_email(async_session, org_id, to=["alice@example.com"])
    await async_session.commit()

    record = await lookup_recipient(async_session, "ALICE@EXAMPLE.COM")
    assert [e.id for e in record.emails] == [email.id]


async def test_lookup_recipient_matches_mixed_case_stored_local_part(async_session):
    """The reverse direction of test_lookup_recipient_normalizes_email_case:
    the STORED address has a mixed-case local part (as a tenant might type
    it), and the DSAR request comes in fully lowercase (as a data subject
    would naturally type their own address)."""
    org_id = uuid.uuid4()
    email = await _make_email(async_session, org_id, to=["Alice@example.com"])
    await async_session.commit()

    record = await lookup_recipient(async_session, "alice@example.com")
    assert [e.id for e in record.emails] == [email.id]


async def test_delete_recipient_data_scrubs_mixed_case_stored_local_part(async_session):
    org_id = uuid.uuid4()
    email = await _make_email(async_session, org_id, to=["Alice@example.com"])
    await async_session.commit()

    summary = await delete_recipient_data(async_session, "alice@example.com")

    assert summary.emails_scrubbed == 1
    await async_session.refresh(email)
    assert email.body_text == ""


async def test_export_recipient_data_returns_json_serializable_dict(async_session):
    org_id = uuid.uuid4()
    await _make_call(async_session, org_id, to_e164=PHONE)
    await async_session.commit()

    data = await export_recipient_data(async_session, PHONE)
    # Must round-trip through json.dumps with no custom encoder.
    encoded = json.dumps(data)
    decoded = json.loads(encoded)
    assert decoded["identifier"] == PHONE
    assert len(decoded["calls"]) == 1
    assert decoded["calls"][0]["to_e164"] == PHONE
    assert isinstance(decoded["calls"][0]["id"], str)
    assert isinstance(decoded["calls"][0]["requested_at"], str)


async def test_delete_recipient_data_clears_content_preserves_suppression_and_audit(
    async_session,
):
    org_id = uuid.uuid4()
    call = await _make_call(async_session, org_id, to_e164=PHONE)
    sup = Suppression(
        organization_id=org_id,
        recipient=PHONE,
        channel="voice",
        reason="recipient_request",
        source="manual",
    )
    async_session.add(sup)
    audit = AuditLog(
        organization_id=org_id,
        action="call.create",
        resource_type="call",
        payload={"to": PHONE},
    )
    async_session.add(audit)
    await async_session.commit()

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.calls_scrubbed == 1
    assert summary.suppressions_preserved == 1

    await async_session.refresh(call)
    await async_session.refresh(sup)
    await async_session.refresh(audit)
    assert call.transcript is None
    # Suppression untouched -- it's kept, not removed.
    assert sup.recipient == PHONE
    # audit_log untouched.
    assert audit.payload == {"to": PHONE}


async def test_delete_recipient_data_clears_email_content(async_session):
    org_id = uuid.uuid4()
    email = await _make_email(async_session, org_id, to=[EMAIL_ADDR])
    await async_session.commit()

    summary = await delete_recipient_data(async_session, EMAIL_ADDR)

    assert summary.emails_scrubbed == 1
    await async_session.refresh(email)
    assert email.body_text == ""
    assert email.body_html is None
    assert email.raw_s3_key is None
    assert email.to_addresses == [EMAIL_ADDR]  # row shell intact


async def test_lookup_recipient_finds_contact_by_phone_and_email(async_session):
    """A manual contact card is DSAR-discoverable by either identifier it
    carries — matched independently, same as the Call/Email sweeps."""
    org_id = uuid.uuid4()
    async_session.add(Contact(organization_id=org_id, name="Alice", phone_e164=PHONE))
    async_session.add(Contact(organization_id=org_id, name="Bob", email=EMAIL_ADDR))
    await async_session.commit()

    phone_record = await lookup_recipient(async_session, PHONE)
    assert [c.name for c in phone_record.contacts] == ["Alice"]
    assert phone_record.calls == []

    email_record = await lookup_recipient(async_session, EMAIL_ADDR)
    assert [c.name for c in email_record.contacts] == ["Bob"]


async def test_lookup_recipient_matches_contact_mixed_case_email(async_session):
    org_id = uuid.uuid4()
    async_session.add(
        Contact(organization_id=org_id, name="Alice", email="Alice@example.com")
    )
    await async_session.commit()

    record = await lookup_recipient(async_session, "alice@example.com")
    assert [c.name for c in record.contacts] == ["Alice"]


async def test_delete_recipient_data_removes_contact(async_session):
    """Unlike calls/sms/emails, a Contact row is deleted outright — its
    entire content *is* the recipient's identifying data, so there's no
    row shell worth preserving once that's gone."""
    org_id = uuid.uuid4()
    contact = Contact(organization_id=org_id, name="Alice", phone_e164=PHONE)
    async_session.add(contact)
    await async_session.commit()
    contact_id = contact.id

    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.contacts_deleted == 1

    remaining = (
        await async_session.execute(select(Contact).where(Contact.id == contact_id))
    ).scalar_one_or_none()
    assert remaining is None


async def test_lookup_finds_inbound_calls_and_texts_by_caller(async_session) -> None:
    import uuid as _uuid

    from hailhq.core.dsar import lookup_recipient
    from hailhq.core.models import Call, PhoneNumber, Sms

    org = _uuid.uuid4()
    pn = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provisioning_state="active",
    )
    async_session.add(pn)
    await async_session.flush()
    async_session.add(
        Call(
            organization_id=org,
            to_number_id=pn.id,
            from_e164="+33612345678",
            to_e164=pn.e164,
            direction="inbound",
            status="completed",
            end_reason="normal_hangup",
            voice_config={},
        )
    )
    async_session.add(
        Sms(
            organization_id=org,
            to_number_id=pn.id,
            from_e164="+33612345678",
            to_e164=pn.e164,
            direction="inbound",
            status="received",
            body="hi",
        )
    )
    await async_session.commit()
    record = await lookup_recipient(async_session, "+33612345678")
    assert len(record.calls) == 1
    assert len(record.sms) == 1


async def test_lookup_ignores_rows_sent_from_the_identifier(async_session) -> None:
    """An outbound row whose *from* number equals the identifier is somebody
    else's conversation (the identifier is a Hail number); only the person's
    own side of each direction matches."""
    import uuid as _uuid

    from hailhq.core.dsar import lookup_recipient
    from hailhq.core.models import Call, PhoneNumber, Sms

    org = _uuid.uuid4()
    pn = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provisioning_state="active",
    )
    async_session.add(pn)
    await async_session.flush()
    async_session.add(
        Call(
            organization_id=org,
            from_number_id=pn.id,
            from_e164=pn.e164,
            to_e164="+33612345678",
            direction="outbound",
            status="completed",
            end_reason="normal_hangup",
            voice_config={},
        )
    )
    async_session.add(
        Sms(
            organization_id=org,
            from_number_id=pn.id,
            from_e164=pn.e164,
            to_e164="+33612345678",
            direction="outbound",
            status="sent",
            body="hi",
        )
    )
    await async_session.commit()
    record = await lookup_recipient(async_session, pn.e164)
    assert record.calls == []
    assert record.sms == []
    callee = await lookup_recipient(async_session, "+33612345678")
    assert len(callee.calls) == 1
    assert len(callee.sms) == 1


def _welcome_call(phone: str, email: str) -> WelcomeCall:
    return WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        phone_e164=phone,
        first_name="Alice",
        workspace_name="Northgate",
        email=email,
        due_at=datetime.now(timezone.utc),
    )


async def test_welcome_call_is_exported_then_keeps_only_its_phone(async_session):
    """An erasure by phone clears the welcome call row and keeps the phone as
    a do-not-call entry: no dial, no second welcome call, no summary email."""
    row = _welcome_call(PHONE, "Other@example.com")
    async_session.add(row)
    await async_session.commit()

    exported = await export_recipient_data(async_session, PHONE)
    assert [w["phone_e164"] for w in exported["welcome_calls"]] == [PHONE]
    json.dumps(exported)

    summary = await delete_recipient_data(async_session, PHONE)

    assert (summary.welcome_calls_blocked, summary.welcome_calls_deleted) == (1, 0)
    await async_session.refresh(row)
    assert (row.phone_e164, row.first_name, row.email, row.workspace_name) == (
        PHONE,
        "",
        "",
        "",
    )
    assert row.opted_out_at is not None and row.summary_sent_at is not None


async def test_welcome_call_found_by_signup_email_any_case(async_session):
    async_session.add(_welcome_call("+14155550199", "Alice@Example.com"))
    await async_session.commit()

    summary = await delete_recipient_data(async_session, EMAIL_ADDR)
    assert summary.welcome_calls_deleted == 1


async def test_opted_out_welcome_call_keeps_only_its_phone(async_session):
    """A person who said no more calls stays blocked after an erasure, like
    a suppression: the row keeps its phone, the rest is cleared."""
    row = _welcome_call(PHONE, EMAIL_ADDR)
    opted_out_at = row.opted_out_at = datetime.now(timezone.utc)
    async_session.add(row)
    await async_session.commit()

    summary = await delete_recipient_data(async_session, EMAIL_ADDR)

    assert summary.welcome_calls_deleted == 0
    await async_session.refresh(row)
    assert (row.phone_e164, row.first_name, row.email, row.workspace_name) == (
        PHONE,
        "",
        "",
        "",
    )
    assert row.opted_out_at == opted_out_at


async def test_member_phone_is_exported_and_cleared_for_every_user(async_session):
    """The phone a member saved goes with the erasure, in every workspace.
    Another member's phone stays."""
    org_id = uuid.uuid4()
    ids = [
        await seed_member(
            async_session, org, name="Sam Lee", email=f"sam{n}@example.com", phone=phone
        )
        for n, (org, phone) in enumerate(
            ((org_id, PHONE), (uuid.uuid4(), PHONE), (org_id, "+14155550199"))
        )
    ]
    await async_session.commit()

    exported = await export_recipient_data(async_session, PHONE)
    # The account's name and email are not the requester's data.
    assert sorted(exported["member_phones"], key=lambda m: m["user_id"]) == sorted(
        ({"user_id": str(i), "phone_number": PHONE} for i in ids[:2]),
        key=lambda m: m["user_id"],
    )

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.member_phones_cleared == 2
    rows = await async_session.execute(
        select(User.id, User.phone_number).execution_options(populate_existing=True)
    )
    assert {user_id: phone for user_id, phone in rows} == {
        ids[0]: None,
        ids[1]: None,
        ids[2]: "+14155550199",
    }


async def test_delete_recipient_data_removes_what_was_said_on_the_call(async_session):
    """A phone call's words are call_events rows: the turns, the tool
    arguments and the pickup words. The call's status events stay."""
    org_id = uuid.uuid4()
    call = await _make_call(async_session, org_id)
    call.transcript = None
    other = await _make_call(async_session, org_id, to_e164="+14155550199")
    for target in (call, other):
        for kind in (
            "user_turn",
            "agent_turn",
            "tool_call",
            "amd_result",
            "state_change",
        ):
            async_session.add(
                CallEvent(call_id=target.id, kind=kind, payload={"text": "hello"})
            )
    await async_session.commit()

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.calls_scrubbed == 1
    rows = (
        await async_session.execute(select(CallEvent.call_id, CallEvent.kind))
    ).all()
    assert [kind for call_id, kind in rows if call_id == call.id] == ["state_change"]
    assert len([kind for call_id, kind in rows if call_id == other.id]) == 5


async def _subscription(session, organization_id) -> WebhookSubscription:
    sub = WebhookSubscription(
        organization_id=organization_id,
        target_url="https://example.com/hook",
        event_types=["call.summarized", "call.completed", "sms.received"],
        secret_encrypted="x",
    )
    session.add(sub)
    await session.flush()
    return sub


async def test_delete_recipient_data_removes_webhook_copies_of_the_words(
    async_session,
):
    """The transcript and the text sent to a webhook are copies: they go, and
    a waiting one is never sent. An event without words stays."""
    org_id = uuid.uuid4()
    sub = await _subscription(async_session, org_id)
    call = await _make_call(async_session, org_id)
    sms = await _make_sms(async_session, org_id)
    other = await _make_call(async_session, org_id, to_e164="+14155550199")
    for event_type, event_id in (
        ("call.summarized", call.id),
        ("call.completed", call.id),
        ("sms.received", sms.id),
        ("call.summarized", other.id),
    ):
        async_session.add(
            WebhookDelivery(
                subscription_id=sub.id,
                event_type=event_type,
                event_id=event_id,
                payload={"data": {"id": str(event_id)}},
            )
        )
    async_session.add(
        SmsEvent(
            sms_id=sms.id,
            organization_id=org_id,
            kind="received",
            payload={"to": PHONE, "body": "hello"},
        )
    )
    await async_session.commit()

    await delete_recipient_data(async_session, PHONE)

    rows = (
        await async_session.execute(
            select(WebhookDelivery.event_type, WebhookDelivery.event_id)
        )
    ).all()
    assert {(t, i) for t, i in rows} == {
        ("call.completed", call.id),
        ("call.summarized", other.id),
    }
    payload = await async_session.scalar(select(SmsEvent.payload))
    assert payload == {"to": PHONE, "body": ""}


async def test_delete_recipient_data_counts_calls_still_running(async_session):
    """Words said after the erasure are new rows: the count tells staff to
    run the request again once those calls end."""
    org_id = uuid.uuid4()
    running = await _make_call(async_session, org_id)
    running.status, running.end_reason = "in_progress", None
    await _make_call(async_session, org_id)
    await async_session.commit()

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.calls_in_progress == 1


async def test_delete_recipient_data_counts_a_call_made_after_the_lookup(
    async_session, session_factory, monkeypatch
):
    """A call made while the erasure ran (a welcome call claimed while the
    erasure waited on its row) is counted too."""
    org_id = uuid.uuid4()
    found = dsar.lookup_recipient

    async def lookup_then_call(session, identifier):
        record = await found(session, identifier)
        async with session_factory() as other:
            call = await _make_call(other, org_id)
            call.status, call.end_reason = "queued", None
            await other.commit()
        return record

    monkeypatch.setattr(dsar, "lookup_recipient", lookup_then_call)

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.calls_in_progress == 1


async def test_welcome_call_signed_up_after_the_lookup_keeps_only_its_phone(
    async_session, session_factory, monkeypatch
):
    """A signup with the phone that commits while the erasure runs is
    blocked and cleared like one found by the lookup."""
    found = dsar.lookup_recipient

    async def lookup_then_signup(session, identifier):
        record = await found(session, identifier)
        async with session_factory() as other:
            other.add(_welcome_call(PHONE, "Other@example.com"))
            await other.commit()
        return record

    monkeypatch.setattr(dsar, "lookup_recipient", lookup_then_signup)

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.welcome_calls_blocked == 1
    row = await async_session.scalar(
        select(WelcomeCall).execution_options(populate_existing=True)
    )
    assert (row.phone_e164, row.first_name, row.email, row.workspace_name) == (
        PHONE,
        "",
        "",
        "",
    )
    assert row.opted_out_at is not None


async def test_deleting_call_words_skips_calls_without_words(
    async_session, session_factory
):
    """A call already cleared is not locked again: a repeated purge does
    not wait on, or write to, every call it cleared before."""
    call = await _make_call(async_session, uuid.uuid4())
    await async_session.execute(
        update(Call).where(Call.id == call.id).values(transcript=null())
    )
    await async_session.commit()

    async with session_factory() as other:
        await other.execute(select(Call.id).where(Call.id == call.id).with_for_update())
        await async_session.execute(text("SET LOCAL lock_timeout = '200ms'"))
        assert await delete_call_words(async_session, Call.id == call.id) == 0
        await async_session.rollback()
        await other.rollback()


async def test_deleting_call_words_waits_for_a_summary_in_flight(
    async_session, session_factory
):
    """The call summary locks the call while it reads the turns and queues
    its webhook: deleting the words waits for it. A phone call keeps its
    words in events, not in ``transcript``: the clearing UPDATE skips it."""
    call = await _make_call(async_session, uuid.uuid4())
    # SQL NULL: ``None`` on a JSONB attribute stores JSON ``null``.
    await async_session.execute(
        update(Call).where(Call.id == call.id).values(transcript=null())
    )
    async_session.add(
        CallEvent(call_id=call.id, kind="user_turn", payload={"text": "hello"})
    )
    await async_session.commit()

    async with session_factory() as summarizer:
        await summarizer.execute(
            select(Call.id).where(Call.id == call.id).with_for_update(key_share=True)
        )
        await async_session.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(DBAPIError, match="lock"):
            await delete_call_words(async_session, Call.id == call.id)
        await async_session.rollback()
        await summarizer.rollback()
