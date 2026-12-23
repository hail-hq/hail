# core/tests/test_sms_ingest.py
"""Tests for inbound SMS ingest: org resolution, idempotent insert,
opt-out handling, and webhook fan-out."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from hailhq.core.compliance_gate import (
    add_suppression,
    check_sms_allowed,
    is_shared_sms_stopped,
    is_suppressed,
)
from hailhq.core.models import (
    PhoneCheck,
    PhoneNumber,
    Sms,
    SmsEvent,
    SmsTrialPhone,
    Suppression,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.sms_ingest import ingest_inbound_sms
from sqlalchemy import select


async def _seed_number(session, organization_id) -> PhoneNumber:
    pn = PhoneNumber(
        organization_id=organization_id,
        e164="+14155559999",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_test",
        provisioning_state="active",
    )
    session.add(pn)
    await session.flush()
    return pn


async def test_ingest_unknown_number_is_dropped_not_error(async_session) -> None:
    result = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+19999999999",  # not registered to anyone
        body="hi",
        provider_message_sid="SM_test_1",
        opt_out_type=None,
    )
    assert result.dropped_reason == "unknown_number"
    assert result.sms_id is None


async def test_ingest_creates_inbound_row_and_fans_out(async_session) -> None:
    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["sms.received"],
        )
    )
    await async_session.commit()

    result = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="hello back",
        provider_message_sid="SM_test_2",
        opt_out_type=None,
    )
    await async_session.commit()

    assert result.sms_id is not None
    sms = (
        await async_session.execute(select(Sms).where(Sms.id == result.sms_id))
    ).scalar_one()
    assert sms.direction == "inbound"
    assert sms.status == "received"
    assert sms.organization_id == org_id

    deliveries = (
        (
            await async_session.execute(
                select(WebhookDelivery).where(
                    WebhookDelivery.event_type == "sms.received"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(deliveries) == 1


async def test_ingest_duplicate_message_sid_is_idempotent(async_session) -> None:
    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await async_session.commit()

    first = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="hi",
        provider_message_sid="SM_dupe",
        opt_out_type=None,
    )
    await async_session.commit()

    second = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="hi",
        provider_message_sid="SM_dupe",
        opt_out_type=None,
    )
    await async_session.commit()

    assert second.sms_id == first.sms_id
    count = (
        (
            await async_session.execute(
                select(Sms).where(Sms.provider_message_sid == "SM_dupe")
            )
        )
        .scalars()
        .all()
    )
    assert len(count) == 1


async def test_ingest_stop_keyword_adds_suppression(async_session) -> None:
    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await async_session.commit()

    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="STOP",
        provider_message_sid="SM_stop",
        opt_out_type="STOP",
    )
    await async_session.commit()

    hit = (
        await async_session.execute(
            select(Suppression).where(
                Suppression.recipient == "+14155551234", Suppression.channel == "sms"
            )
        )
    ).scalar_one_or_none()
    assert hit is not None
    assert hit.source == "stop_keyword"


async def test_ingest_start_removes_suppression(async_session) -> None:
    from hailhq.core.compliance_gate import add_suppression

    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await add_suppression(
        async_session,
        organization_id=org_id,
        recipient="+14155551234",
        channel="sms",
        reason="prior stop",
        source="stop_keyword",
    )
    await async_session.commit()

    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="START",
        provider_message_sid="SM_start",
        opt_out_type="START",
    )
    await async_session.commit()

    hit = (
        await async_session.execute(
            select(Suppression).where(
                Suppression.recipient == "+14155551234", Suppression.channel == "sms"
            )
        )
    ).scalar_one_or_none()
    assert hit is None


async def test_ingest_sets_to_number_id_and_null_from_number_id(async_session) -> None:
    org_id = uuid.uuid4()
    number = await _seed_number(async_session, org_id)
    await async_session.commit()

    result = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="hi",
        provider_message_sid="SM_numfk",
        opt_out_type=None,
    )
    await async_session.commit()

    sms = (
        await async_session.execute(select(Sms).where(Sms.id == result.sms_id))
    ).scalar_one()
    assert sms.to_number_id == number.id
    assert sms.from_number_id is None


async def test_help_keyword_sends_reply_when_enabled(
    async_session, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    from hailhq.core import config
    from hailhq.core.providers.sms import ProviderSmsResult

    monkeypatch.setattr(config.settings, "hail_sms_compliance_replies_enabled", True)
    provider = AsyncMock()
    provider.send_sms.return_value = ProviderSmsResult(
        provider_message_sid="SM_reply", status="queued", segment_count=1
    )

    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await async_session.commit()

    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="HELP",
        provider_message_sid="SM_help",
        opt_out_type=None,
        provider=provider,
    )
    await async_session.commit()

    provider.send_sms.assert_awaited_once()
    kwargs = provider.send_sms.await_args.kwargs
    assert kwargs["from_e164"] == "+14155559999"  # org receiving number
    assert kwargs["to_e164"] == "+14155551234"  # external sender


async def test_stop_reply_nonterminal_status_persists_and_keeps_suppression(
    async_session, monkeypatch
) -> None:
    """A provider status outside sms_status_check (e.g. Twilio "accepted")
    must be normalized before the reply row is flushed — otherwise the flush
    raises and rolls back the inbound row + STOP suppression. Also asserts the
    persisted outbound reply row fields."""
    from unittest.mock import AsyncMock

    from hailhq.core import config
    from hailhq.core.models import Suppression
    from hailhq.core.providers.sms import ProviderSmsResult

    monkeypatch.setattr(config.settings, "hail_sms_compliance_replies_enabled", True)
    provider = AsyncMock()
    provider.send_sms.return_value = ProviderSmsResult(
        provider_message_sid="SM_reply_acc", status="accepted", segment_count=1
    )

    org_id = uuid.uuid4()
    number = await _seed_number(async_session, org_id)
    await async_session.commit()

    result = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="STOP",
        provider_message_sid="SM_stop_acc",
        opt_out_type="STOP",
        provider=provider,
    )
    await async_session.commit()

    # Inbound row + STOP suppression survived (no rollback from a bad status).
    assert result.sms_id is not None
    suppression = (
        await async_session.execute(
            select(Suppression).where(Suppression.recipient == "+14155551234")
        )
    ).scalar_one_or_none()
    assert suppression is not None

    # The persisted outbound reply row has a normalized, CHECK-valid status.
    reply = (
        await async_session.execute(
            select(Sms).where(
                Sms.provider_message_sid == "SM_reply_acc", Sms.direction == "outbound"
            )
        )
    ).scalar_one()
    assert reply.status == "sent"
    assert reply.from_number_id == number.id
    assert reply.to_number_id is None
    assert reply.to_e164 == "+14155551234"


async def test_help_keyword_no_reply_when_disabled(async_session, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from hailhq.core import config

    monkeypatch.setattr(config.settings, "hail_sms_compliance_replies_enabled", False)
    provider = AsyncMock()

    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await async_session.commit()

    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="HELP",
        provider_message_sid="SM_help2",
        opt_out_type=None,
        provider=provider,
    )
    provider.send_sms.assert_not_awaited()


async def test_stop_writes_suppression_regardless_of_reply_flag(
    async_session, monkeypatch
) -> None:
    from hailhq.core import config

    monkeypatch.setattr(config.settings, "hail_sms_compliance_replies_enabled", False)

    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await async_session.commit()

    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164="+14155551234",
        to_e164="+14155559999",
        body="STOP",
        provider_message_sid="SM_stop_flagoff",
        opt_out_type="STOP",
        provider=None,
    )
    await async_session.commit()

    hit = (
        await async_session.execute(
            select(Suppression).where(Suppression.recipient == "+14155551234")
        )
    ).scalar_one_or_none()
    assert hit is not None


async def test_browser_quota_still_acknowledges_stop_start_help_once(
    async_session, monkeypatch
):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from hailhq.core.compliance_gate import is_suppressed
    from hailhq.core.config import settings
    from hailhq.core.models import Call
    from hailhq.core.providers.sms import ProviderSmsResult

    org = uuid.uuid4()
    call = Call(
        organization_id=org,
        transport="browser",
        provider="browser",
        status="in_progress",
        voice_config={},
        max_duration_seconds=300,
        answered_at=datetime.now(timezone.utc),
        metadata_={"browser_trial": True, "browser_contacts": {"sms": "+46705550123"}},
    )
    async_session.add(call)
    await async_session.flush()
    number = PhoneNumber(
        organization_id=None,
        is_pool=True,
        e164="+14155550111",
        country_code="US",
        number_type="local",
        provider="twilio",
        provider_resource_id="pool",
        provisioning_state="active",
        reserved_call_id=call.id,
    )
    async_session.add(number)
    await async_session.flush()
    call.metadata_ = {**call.metadata_, "browser_sms_number_id": str(number.id)}
    for i in range(3):
        async_session.add(
            Sms(
                organization_id=org,
                direction="inbound",
                status="received",
                from_e164="+46705550123",
                to_e164=number.e164,
                to_number_id=number.id,
                body="Test",
                provider="twilio",
                provider_message_sid=f"quota-{i}",
                metadata_={"browser_trial": True, "call_id": str(call.id)},
            )
        )
    await async_session.commit()
    monkeypatch.setattr(settings, "hail_sms_compliance_replies_enabled", True)
    provider = AsyncMock()
    replies = []

    async def send(**kwargs):
        replies.append(kwargs["body"])
        return ProviderSmsResult(
            provider_message_sid=f"ack-{len(replies)}",
            status="sent",
            segment_count=1,
            error_code=None,
        )

    provider.send_sms.side_effect = send

    async def incoming(keyword, sid, sender_provider=provider):
        result = await ingest_inbound_sms(
            async_session,
            carrier="twilio",
            from_e164="+46705550123",
            to_e164=number.e164,
            body=keyword,
            provider_message_sid=sid,
            opt_out_type=None,
            provider=sender_provider,
        )
        await async_session.commit()
        return result

    for keyword, reply in (
        ("STOP", settings.hail_sms_stop_reply),
        ("START", settings.hail_sms_start_reply),
        ("HELP", settings.hail_sms_help_reply),
    ):
        await incoming(keyword, keyword)
        assert replies[-1] == reply
        count = provider.send_sms.await_count
        await incoming(keyword, keyword)
        assert provider.send_sms.await_count == count
        assert await is_suppressed(async_session, org, "+46705550123", "sms") is (
            keyword == "STOP"
        )
    assert provider.send_sms.await_count == 3
    assert (
        await incoming("Ordinary fourth text", "fourth")
    ).dropped_reason == "browser_inbound_limit"
    assert (
        await incoming("STOP", "preview-stop", None)
    ).dropped_reason == "browser_inbound_limit"
    assert await is_suppressed(async_session, org, "+46705550123", "sms")
    assert provider.send_sms.await_count == 3

    await incoming("START", "preview-start", None)
    await incoming("HELP", "preview-help", None)
    assert not await is_suppressed(async_session, org, "+46705550123", "sms")
    assert provider.send_sms.await_count == 3
    rows = (
        (await async_session.execute(select(Sms).where(Sms.direction == "inbound")))
        .scalars()
        .all()
    )
    assert sum(bool(row.metadata_.get("browser_compliance")) for row in rows) == 3
    assert len(rows) == 6  # three normal texts plus three deduped control messages


async def test_sms_received_payload_names_the_compliance_keyword(async_session) -> None:
    """STOP, HELP and a START from an opted-out sender carry the keyword, also
    through synonyms and Twilio's OptOutType. An ordinary text, and a YES from a
    sender who never opted out, carry null. The /v1/events row matches."""
    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["sms.received"],
        )
    )
    await async_session.commit()

    texts = [
        ("+14155551234", "hello", None, None),
        ("+14155551235", " yes ", None, None),
        ("+14155551234", "help", None, "HELP"),
        ("+14155551234", "info", None, "HELP"),
        ("+14155551234", "Stop", None, "STOP"),
        ("+14155551234", "START", None, "START"),
        ("+14155551236", "end", None, "STOP"),
        ("+14155551237", "please stop texting me", "STOP", "STOP"),
        # No opt-out type, as from Telnyx: the body alone decides.
        ("+14155551238", "quit", None, "STOP"),
    ]
    for index, (sender, body, opt_out_type, _) in enumerate(texts):
        await ingest_inbound_sms(
            async_session,
            carrier="twilio",
            from_e164=sender,
            to_e164="+14155559999",
            body=body,
            provider_message_sid=f"SM_keyword_{index}",
            opt_out_type=opt_out_type,
        )
        await async_session.commit()

    deliveries = (
        (
            await async_session.execute(
                select(WebhookDelivery).where(
                    WebhookDelivery.event_type == "sms.received"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(deliveries) == len(texts)
    by_body = {d.payload["data"]["body"]: d.payload["data"] for d in deliveries}
    events = (
        (
            await async_session.execute(
                select(SmsEvent).where(SmsEvent.kind == "received")
            )
        )
        .scalars()
        .all()
    )
    event_by_body = {e.payload["body"]: e.payload for e in events}
    for _, body, _, keyword in texts:
        assert by_body[body]["compliance_keyword"] == keyword
        assert event_by_body[body]["compliance_keyword"] == keyword


async def test_opt_out_words_with_punctuation_and_fcc_words(async_session) -> None:
    """'Stop.', 'STOP!', REVOKE and OPT OUT suppress the sender. A keyword
    inside a sentence does not."""
    from hailhq.core.compliance_gate import is_suppressed

    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await async_session.commit()

    texts = [
        ("+14155551301", "Stop.", True),
        ("+14155551302", "STOP!", True),
        ("+14155551303", "  revoke ", True),
        ("+14155551304", "Opt  out", True),
        ("+14155551305", "opt-out", True),
        ("+14155551306", "OPTOUT 🛑", True),
        ("+14155551307", "please stop texting me", False),
        ("+14155551308", "stopped by today", False),
        ("+14155551309", "_STOP_", True),
    ]
    for index, (sender, body, _) in enumerate(texts):
        await ingest_inbound_sms(
            async_session,
            carrier="twilio",
            from_e164=sender,
            to_e164="+14155559999",
            body=body,
            provider_message_sid=f"SM_optout_{index}",
            opt_out_type=None,
        )
        await async_session.commit()

    for sender, body, suppressed in texts:
        assert (
            await is_suppressed(async_session, org_id, sender, "sms")
        ) is suppressed, body


async def test_end_punctuation_does_not_widen_start_or_help(async_session) -> None:
    """'Yes.' from an opted-out sender keeps them opted out, and 'Help?' stays
    a normal text for the agent (compliance_keyword null)."""
    from hailhq.core.compliance_gate import add_suppression, is_suppressed

    org_id = uuid.uuid4()
    await _seed_number(async_session, org_id)
    await add_suppression(
        async_session,
        organization_id=org_id,
        recipient="+14155551401",
        channel="sms",
        reason="prior stop",
        source="stop_keyword",
    )
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["sms.received"],
        )
    )
    await async_session.commit()

    for index, (sender, body) in enumerate(
        [("+14155551401", "Yes."), ("+14155551402", "Help?")]
    ):
        await ingest_inbound_sms(
            async_session,
            carrier="twilio",
            from_e164=sender,
            to_e164="+14155559999",
            body=body,
            provider_message_sid=f"SM_loose_{index}",
            opt_out_type=None,
        )
        await async_session.commit()

    assert await is_suppressed(async_session, org_id, "+14155551401", "sms")
    deliveries = (
        (
            await async_session.execute(
                select(WebhookDelivery).where(
                    WebhookDelivery.event_type == "sms.received"
                )
            )
        )
        .scalars()
        .all()
    )
    assert {
        d.payload["data"]["body"]: d.payload["data"]["compliance_keyword"]
        for d in deliveries
    } == {
        "Yes.": None,
        "Help?": None,
    }


async def _trial_number(session) -> PhoneNumber:
    number = PhoneNumber(
        organization_id=None,
        is_pool=True,
        pool_purpose="sms_trial",
        e164="+18005550199",
        country_code="US",
        number_type="toll_free",
        capabilities=["sms"],
        provider="twilio",
        provider_resource_id="PN_trial",
        provisioning_state="active",
    )
    session.add(number)
    await session.commit()
    return number


async def _reply(session, body, *, sender="+14155550142", sid=None):
    return await ingest_inbound_sms(
        session,
        carrier="twilio",
        from_e164=sender,
        to_e164="+18005550199",
        body=body,
        provider_message_sid=sid or f"SM{uuid.uuid4().hex}",
        opt_out_type=None,
    )


async def _verified_trial_phone(
    session, phone="+14155550142", *, status="verified", pending_phone=None
) -> uuid.UUID:
    org = uuid.uuid4()
    session.add(
        SmsTrialPhone(
            organization_id=org,
            phone_e164=phone,
            pending_phone_e164=pending_phone,
            status=status,
            verified_at=datetime.now(timezone.utc) if status == "verified" else None,
            consent_version="test",
            consent_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()
    return org


async def test_reply_to_a_trial_texting_number_is_dropped(async_session):
    """A trial number is a pool number with no workspace: a reply (the trial
    footer says Hail does not read replies) is stored nowhere."""
    await _trial_number(async_session)
    await _verified_trial_phone(async_session)
    for body in ("thanks", "HELP"):
        result = await _reply(async_session, body)
        assert result.sms_id is None
        assert result.dropped_reason == "unknown_number"
    assert (await async_session.execute(select(Sms))).first() is None


async def test_stop_to_a_trial_number_suppresses_the_trial_phone(async_session):
    """STOP to a trial number opts the phone out for the workspace that
    verified it, so its trial sends are refused by the consent check; START
    opts it back in."""
    await _trial_number(async_session)
    org = await _verified_trial_phone(async_session)
    other = await _verified_trial_phone(async_session, phone="+14155550143")

    result = await _reply(async_session, "STOP")
    await async_session.commit()
    assert result.sms_id is None and result.dropped_reason == "trial_number_keyword"
    assert await is_suppressed(async_session, org, "+14155550142", "sms")
    assert not await is_suppressed(async_session, other, "+14155550142", "sms")
    row = (
        await async_session.execute(
            select(Suppression).where(Suppression.channel == "sms")
        )
    ).scalar_one()
    assert row.source == "trial_stop_keyword"
    gate = await check_sms_allowed(async_session, org, "+14155550142")
    assert not gate.allowed

    await _reply(async_session, "START")
    await async_session.commit()
    assert not await is_suppressed(async_session, org, "+14155550142", "sms")
    assert (await async_session.execute(select(Sms))).first() is None


async def test_stop_to_a_trial_number_suppresses_every_workspace_with_the_phone(
    async_session,
):
    """A phone that got a code but is not verified yet (a pending row, or
    the new phone waiting beside a verified one) is opted out too, in every
    workspace that holds it, so no more codes go to it."""
    phone = "+14155550142"
    await _trial_number(async_session)
    verified = await _verified_trial_phone(async_session, phone)
    pending = await _verified_trial_phone(async_session, phone, status="pending")
    switching = await _verified_trial_phone(
        async_session, "+14155550143", pending_phone=phone
    )
    unrelated = await _verified_trial_phone(async_session, "+14155550144")

    await _reply(async_session, "STOP", sender=phone)
    await async_session.commit()
    for org in (verified, pending, switching):
        assert await is_suppressed(async_session, org, phone, "sms")
    assert not await is_suppressed(async_session, unrelated, phone, "sms")

    await _reply(async_session, "START", sender=phone)
    await async_session.commit()
    for org in (verified, pending, switching):
        assert not await is_suppressed(async_session, org, phone, "sms")


async def test_start_to_a_trial_number_keeps_a_workspaces_own_stop(async_session):
    """START to a trial number removes only the opt-out a STOP to a trial
    number made. A STOP the phone sent to the workspace's own number stays."""
    phone = "+14155550142"
    await _trial_number(async_session)
    own = await _verified_trial_phone(async_session, phone)
    trial_only = await _verified_trial_phone(async_session, phone, status="pending")
    await add_suppression(
        async_session,
        organization_id=own,
        recipient=phone,
        channel="sms",
        reason="recipient replied STOP",
        source="stop_keyword",
    )
    await async_session.commit()

    await _reply(async_session, "STOP", sender=phone)
    await async_session.commit()
    rows = {
        r.organization_id: r.source
        for r in (
            await async_session.execute(
                select(Suppression).where(Suppression.channel == "sms")
            )
        ).scalars()
    }
    assert rows == {own: "stop_keyword", trial_only: "trial_stop_keyword"}

    await _reply(async_session, "START", sender=phone)
    await async_session.commit()
    assert await is_suppressed(async_session, own, phone, "sms")
    assert not await is_suppressed(async_session, trial_only, phone, "sms")


async def _phone_check(
    session, phone="+14155550142", *, shared: bool = True
) -> uuid.UUID:
    """A phone check row. ``shared``: it got a code text from the shared
    number."""
    org = uuid.uuid4()
    session.add(
        PhoneCheck(
            organization_id=org,
            phone_e164=phone,
            method="sms" if shared else "call",
            send_log=[],
        )
    )
    await session.commit()
    return org


async def test_stop_to_the_shared_number_stops_its_code_texts(
    async_session,
):
    """The shared number also sends phone check codes, which say "Reply
    STOP to opt out". STOP adds one platform-wide shared_sms opt-out, so
    the shared number sends the phone no more codes for any workspace, but
    suppresses nothing for the workspaces' own numbers. Its trial
    workspaces are suppressed as before. START undoes both."""
    phone = "+14155550142"
    await _trial_number(async_session)
    texted = await _phone_check(async_session, phone)
    call_only = await _phone_check(async_session, phone, shared=False)
    trial = await _verified_trial_phone(async_session, phone)

    result = await _reply(async_session, "STOP", sender=phone)
    await async_session.commit()
    assert result.sms_id is None and result.dropped_reason == "trial_number_keyword"
    assert await is_shared_sms_stopped(async_session, phone)
    for org in (texted, call_only):
        assert not await is_suppressed(async_session, org, phone, "sms")
    assert await is_suppressed(async_session, trial, phone, "sms")
    rows = (await async_session.execute(select(Suppression))).scalars().all()
    assert {(r.organization_id, r.channel, r.source) for r in rows} == {
        (None, "shared_sms", "shared_stop_keyword"),
        (trial, "sms", "trial_stop_keyword"),
    }

    await _reply(async_session, "START", sender=phone)
    await async_session.commit()
    assert not await is_shared_sms_stopped(async_session, phone)
    assert not await is_suppressed(async_session, trial, phone, "sms")


async def test_stop_from_any_phone_to_the_shared_number_is_kept(async_session):
    """No workspace needs to know the phone: the opt-out is kept anyway, so
    a workspace created later cannot text it a code from the shared
    number either."""
    await _trial_number(async_session)
    result = await _reply(async_session, "STOP", sender="+14155550199")
    await async_session.commit()
    assert result.dropped_reason == "trial_number_keyword"
    assert await is_shared_sms_stopped(async_session, "+14155550199")


async def test_help_to_the_shared_number_from_a_phone_check_phone(async_session):
    """HELP from a phone check phone is handled as HELP from a trial phone:
    dropped, stored nowhere, no opt-out."""
    await _trial_number(async_session)
    org = await _phone_check(async_session)
    trial_phone = "+14155550143"
    await _verified_trial_phone(async_session, trial_phone)
    checked = await _reply(async_session, "HELP")
    from_trial = await _reply(async_session, "HELP", sender=trial_phone)
    assert (checked.sms_id, checked.dropped_reason) == (
        from_trial.sms_id,
        from_trial.dropped_reason,
    )
    assert checked.sms_id is None
    assert not await is_suppressed(async_session, org, "+14155550142", "sms")
    assert (await async_session.execute(select(Sms))).first() is None
