"""Tests for DSAR (Data Subject Access Request) tooling.

Covers: lookup finds matching calls/emails/suppressions across channels;
delete clears content but preserves suppression + audit rows; export
returns a JSON-able structure.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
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
    FreeCodeSend,
    OnboardingSetup,
    PhoneNumber,
    Sms,
    Suppression,
    WebhookDelivery,
    WebhookSubscription,
    WelcomeCall,
)
from hailhq.core.schemas import TRANSCRIPT_ERASED_META
from hailhq.core.testing.numbers import unique_e164
from sqlalchemy import select

PHONE = "+14155551234"
EMAIL_ADDR = "alice@example.com"


async def _make_call(session, organization_id, *, to_e164=PHONE) -> Call:
    pn = PhoneNumber(
        organization_id=organization_id,
        e164=unique_e164(),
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
        e164=unique_e164(),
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


async def test_welcome_call_found_exported_and_deleted_by_phone(async_session):
    """Hail's welcome call row holds the person's phone, name and email:
    an erasure request finds it, exports it and deletes it."""
    async_session.add(_welcome_call(PHONE, "Other@example.com"))
    await async_session.commit()

    assert len((await lookup_recipient(async_session, PHONE)).welcome_calls) == 1
    exported = await export_recipient_data(async_session, PHONE)
    assert [w["phone_e164"] for w in exported["welcome_calls"]] == [PHONE]
    json.dumps(exported)

    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.welcome_calls_deleted == 1
    assert (await async_session.execute(select(WelcomeCall))).first() is None


async def test_onboarding_phone_found_exported_and_cleared(async_session):
    """The phone a person gave at onboarding: found, exported, and cleared
    from the workspace's setup, which stays."""
    org = uuid.uuid4()
    async_session.add(
        OnboardingSetup(organization_id=org, choices={"phone": PHONE, "goal": "x"})
    )
    await async_session.commit()

    exported = await export_recipient_data(async_session, PHONE)
    assert [o["choices"]["phone"] for o in exported["onboarding_setups"]] == [PHONE]
    json.dumps(exported)

    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.onboarding_setups_scrubbed == 1
    row = await async_session.get(OnboardingSetup, org, populate_existing=True)
    assert row.choices == {"phone": "", "goal": "x"}


async def test_welcome_call_found_by_signup_email_any_case(async_session):
    async_session.add(_welcome_call("+14155550199", "Alice@Example.com"))
    await async_session.commit()

    summary = await delete_recipient_data(async_session, EMAIL_ADDR)
    assert summary.welcome_calls_deleted == 1


async def test_opted_out_welcome_call_keeps_only_its_phone(async_session):
    """A person who said no more calls stays blocked after an erasure, like
    a suppression: the row keeps its phone, the rest is cleared."""
    row = _welcome_call(PHONE, EMAIL_ADDR)
    row.opted_out_at = datetime.now(timezone.utc)
    async_session.add(row)
    await async_session.commit()

    summary = await delete_recipient_data(async_session, PHONE)

    assert summary.welcome_calls_deleted == 0
    await async_session.refresh(row)
    assert (row.phone_e164, row.first_name, row.email, row.workspace_name) == (
        PHONE,
        "",
        "",
        "",
    )


async def test_free_code_send_keeps_its_count_without_the_phone(async_session):
    """A code send names the phone it went to: exported, and erasure
    clears the phone but keeps the row, so the rate limits on codes per
    workspace and per person still count it."""
    org, user = uuid.uuid4(), uuid.uuid4()
    async_session.add(
        FreeCodeSend(
            kind="trial",
            organization_id=org,
            user_id=user,
            phone_e164=PHONE,
            sent_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    exported = await export_recipient_data(async_session, PHONE)
    assert [f["phone_e164"] for f in exported["free_code_sends"]] == [PHONE]
    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.free_code_sends_cleared == 1
    row = (await async_session.execute(select(FreeCodeSend))).scalar_one()
    assert (row.organization_id, row.user_id, row.phone_e164) == (org, user, None)


async def test_notices_about_the_persons_call_are_found_and_cleared(async_session):
    """A notice to the team names the caller: found by its call, in the
    call's workspace only. A customer's own message with a call_id is not one."""
    org_id = uuid.uuid4()
    call = await _make_call(async_session, org_id, to_e164=PHONE)
    ref = {"call_id": str(call.id)}

    async def email(org, metadata):
        row = await _make_email(async_session, org, to=["team@example.com"])
        row.metadata_ = metadata
        return row

    summary = await email(org_id, ref | {"call_summary_to": "x"})
    handover = await email(org_id, ref | {"handover_contact_id": "x"})
    by_agent = await email(org_id, ref | {"tool_invocation_id": "x"})
    others = [
        await email(org_id, ref),
        await email(uuid.uuid4(), ref | {"call_summary_to": "x"}),
    ]
    text = await _make_sms(async_session, org_id, to_e164=unique_e164())
    text.metadata_ = ref | {"handover_contact_id": "x"}
    await async_session.commit()

    record = await lookup_recipient(async_session, PHONE)
    assert {e.id for e in record.emails} == {
        summary.id,
        handover.id,
        by_agent.id,
    }
    assert [s.id for s in record.sms] == [text.id]
    # The export holds what the notices say, not which colleagues got them.
    exported = await export_recipient_data(async_session, PHONE)
    assert all(e["body_text"] for e in exported["emails"])
    assert "team@example.com" not in json.dumps(exported)
    assert text.to_e164 not in json.dumps(exported)
    await delete_recipient_data(async_session, PHONE)
    for row in (summary, handover, by_agent, text, *others):
        await async_session.refresh(row)
    assert (summary.subject, summary.body_text, handover.body_text) == ("", "", "")
    assert (by_agent.subject, by_agent.body_text, text.body) == ("", "", "")
    assert all(o.body_text for o in others)


async def test_spoken_turns_are_exported_and_cleared(async_session):
    org_id = uuid.uuid4()
    call = await _make_call(async_session, org_id, to_e164=PHONE)
    other = await _make_call(async_session, org_id, to_e164=unique_e164())
    rows = [
        CallEvent(call_id=c.id, kind="user_turn", payload={"text": "My name is Sam."})
        for c in (call, other)
    ]
    async_session.add_all(rows)
    await async_session.commit()

    [exported] = (await export_recipient_data(async_session, PHONE))["calls"]
    assert [t["text"] for t in exported["turns"]] == ["My name is Sam."]
    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.calls_scrubbed == 1
    for row in rows:
        await async_session.refresh(row)
    assert rows[0].payload == {}
    assert rows[1].payload == {"text": "My name is Sam."}


async def test_the_persons_calls_get_the_same_clear_as_the_transcript_setting(
    async_session,
):
    """One function says what cleared means: the words of each turn, what
    the agent passed to its tools, the pickup words, the stored summary
    event and the mark. Another person's call is left alone."""
    org_id = uuid.uuid4()
    call = await _make_call(async_session, org_id, to_e164=PHONE)
    other = await _make_call(async_session, org_id, to_e164=unique_e164())
    tool = {
        "calls": [
            {
                "name": "book",
                "ok": True,
                "arguments": {"name": "Sam Lee"},
                "result": "Booked for Sam Lee.",
            }
        ]
    }
    rows = []
    for c in (call, other):
        rows += [
            CallEvent(call_id=c.id, kind="agent_turn", payload={"text": "Hello."}),
            CallEvent(call_id=c.id, kind="tool_call", payload=tool),
            CallEvent(
                call_id=c.id,
                kind="amd_result",
                payload={"result": "human", "transcript": "Sam speaking."},
            ),
        ]
    async_session.add_all(rows)
    subscription = WebhookSubscription(
        organization_id=org_id,
        target_url="https://example.com/hook",
        secret_encrypted="s",
        event_types=["call.summarized"],
    )
    async_session.add(subscription)
    await async_session.flush()
    deliveries = [
        WebhookDelivery(
            subscription_id=subscription.id,
            event_type="call.summarized",
            event_id=c.id,
            status="succeeded",
            response_status=200,
            response_body="Sam Lee moved the appointment.",
            payload={
                "type": "call.summarized",
                "data": {
                    "id": str(c.id),
                    "transcript": [{"role": "user", "text": "I am Sam Lee."}],
                    "summary": "Sam Lee moved the appointment.",
                },
            },
        )
        for c in (call, other)
    ]
    async_session.add_all(deliveries)
    await async_session.commit()

    summary = await delete_recipient_data(async_session, PHONE)
    assert summary.calls_scrubbed == 1
    for row in (*rows, *deliveries, call, other):
        await async_session.refresh(row)
    turn, tools, pickup = rows[:3]
    assert turn.payload == {}
    assert tools.payload == {"calls": [{"name": "book", "ok": True}]}
    assert pickup.payload == {"result": "human"}
    mine, theirs = deliveries
    assert mine.payload["data"] == {
        "id": str(call.id),
        "transcript": [],
        "summary": None,
    }
    assert mine.response_body is None
    assert call.transcript is None
    assert TRANSCRIPT_ERASED_META in call.metadata_

    assert rows[3].payload == {"text": "Hello."}
    assert rows[4].payload == tool
    assert rows[5].payload["transcript"] == "Sam speaking."
    assert theirs.payload["data"]["summary"] == "Sam Lee moved the appointment."
    assert theirs.response_body
    assert TRANSCRIPT_ERASED_META not in (other.metadata_ or {})


@pytest.mark.parametrize(
    "key",
    ["recordings/30d/org/call/audio.ogg", "recordings-kept/org/call/audio.ogg"],
)
async def test_the_persons_recording_is_deleted_whatever_its_folder(
    async_session, monkeypatch, key
):
    """A recording kept while the account is open has no storage rule that
    expires it: the erase deletes the object by the key on the call."""
    storage = Mock()
    monkeypatch.setattr("hailhq.core.recordings.recording_storage", lambda: storage)
    call = await _make_call(async_session, uuid.uuid4(), to_e164=PHONE)
    call.recording_s3_key = key
    call.metadata_ = {"recording_enabled": True, "recording_status": "ready"}
    await async_session.commit()

    await delete_recipient_data(async_session, PHONE)
    await async_session.commit()
    await async_session.refresh(call)
    storage.delete_object.assert_called_once()
    assert storage.delete_object.call_args.kwargs["Key"] == key
    assert call.recording_s3_key is None
    assert call.metadata_["recording_status"] == "erased"
    assert TRANSCRIPT_ERASED_META in call.metadata_


async def test_a_live_call_of_the_person_is_cleared_and_left_to_the_sweep(
    async_session,
):
    call = await _make_call(async_session, uuid.uuid4(), to_e164=PHONE)
    call.status, call.end_reason = "in_progress", None
    async_session.add(
        CallEvent(call_id=call.id, kind="user_turn", payload={"text": "I am Sam."})
    )
    await async_session.commit()
    await delete_recipient_data(async_session, PHONE)
    await async_session.commit()
    await async_session.refresh(call)
    assert call.transcript is None
    assert TRANSCRIPT_ERASED_META not in call.metadata_
    assert call.metadata_["transcript_retention_days"] == 0
