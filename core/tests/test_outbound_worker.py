"""OutboundForwardWorker: drains status='queued' forward rows via the provider."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError
from hailhq.core.agent_caps import AGENT_OUTBOUND_DISABLED_FLAG
from hailhq.core.billing import has_funds
from hailhq.core.models import (
    AccountCredit,
    ChannelSuspension,
    Email,
    EmailAttachment,
    EmailDomain,
    Organization,
    PlatformFlag,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.outbound_worker import EMAIL_SUSPENDED, OutboundForwardWorker
from hailhq.core.providers.email.base import ProviderSendResult
from sqlalchemy import select


def _domain(org_id):
    return EmailDomain(
        organization_id=org_id,
        kind="hail_mail",
        domain="alice+acme@mail.hail.so",
        local_prefix_workspace="alice",
        local_prefix_name="acme",
        verification_status="verified",
        provider="ses",
        verified_at=datetime.now(timezone.utc),
    )


def _queued_forward(org_id, domain_id, inbound_id, headers=None):
    return Email(
        organization_id=org_id,
        email_domain_id=domain_id,
        direction="outbound",
        from_address="noreply+acme@mail.hail.so",
        to_addresses=["ops@example.com"],
        reply_to="alice@example.com",
        subject="Fwd: hi",
        body_text="forwarded",
        status="queued",
        provider="ses",
        metadata_={
            "forwarded_from": str(inbound_id),
            "forward_headers": headers or {"X-Hail-Forward-Hops": "1"},
        },
    )


def _worker(async_session, provider, s3=None, usage_callback=None, funds_check=None):
    @asynccontextmanager
    async def session_factory():
        yield async_session

    return OutboundForwardWorker(
        session_factory=session_factory,
        provider_factory=lambda: provider,
        s3_factory=lambda: s3 or AsyncMock(),
        usage_callback=usage_callback,
        funds_check=funds_check,
    )


@pytest.mark.asyncio
async def test_tick_sends_queued_forward_and_marks_sent(async_session):
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound_id = uuid.uuid4()
    row = _queued_forward(org_id, dom.id, inbound_id)
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-1")

    processed = await _worker(async_session, provider).tick()
    assert processed == 1

    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "sent"
    assert refreshed.provider_message_id == "ses-1"
    kwargs = provider.send_email.await_args.kwargs
    assert kwargs["headers"]["X-Hail-Forward-Hops"] == "1"
    assert kwargs["organization_id"] == org_id


@pytest.mark.asyncio
async def test_kill_switch_defers_agent_org_forward(async_session):
    """The agent-outbound kill switch halts inbound-forward relay for
    agent-origin orgs: the row stays queued (deferred, not failed) and the
    provider is never called, so it resumes when the switch is cleared."""
    org_id = uuid.uuid4()
    async_session.add(Organization(id=org_id, origin="agent"))
    async_session.add(PlatformFlag(key=AGENT_OUTBOUND_DISABLED_FLAG, value="true"))
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    processed = await _worker(async_session, provider).tick()

    assert processed == 0  # deferred, not counted as processed
    provider.send_email.assert_not_awaited()
    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "queued"


@pytest.mark.asyncio
async def test_kill_switch_does_not_touch_human_org_forward(async_session):
    """A human-origin org's forward is unaffected by the kill switch flag."""
    org_id = uuid.uuid4()
    async_session.add(Organization(id=org_id, origin="human"))
    async_session.add(PlatformFlag(key=AGENT_OUTBOUND_DISABLED_FLAG, value="true"))
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-1")
    processed = await _worker(async_session, provider).tick()

    assert processed == 1
    provider.send_email.assert_awaited_once()


@pytest.mark.asyncio
async def test_tick_meters_sent_forward(async_session):
    """Each delivered forward is a billable outbound send: the worker invokes
    the usage callback once per row it marks ``sent``, keyed by org + row id."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    await async_session.commit()
    email_id = row.id

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-1")
    usage = AsyncMock()

    await _worker(async_session, provider, usage_callback=usage).tick()

    usage.assert_awaited_once_with(organization_id=org_id, forward_email_id=email_id)


@pytest.mark.asyncio
async def test_tick_does_not_meter_failed_forward(async_session):
    """A forward that never sends must not be billed."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.side_effect = RuntimeError("ses down")
    usage = AsyncMock()

    await _worker(async_session, provider, usage_callback=usage).tick()

    usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_tick_survives_metering_failure(async_session):
    """Metering is best-effort: a raising usage callback must not roll back or
    re-send delivery — the row stays ``sent`` and the tick completes normally."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-1")
    usage = AsyncMock(side_effect=RuntimeError("ledger down"))

    processed = await _worker(async_session, provider, usage_callback=usage).tick()

    assert processed == 1
    usage.assert_awaited_once()
    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "sent"


@pytest.mark.asyncio
async def test_tick_reattaches_inbound_attachments(async_session):
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()

    inbound = Email(
        organization_id=org_id,
        email_domain_id=dom.id,
        direction="inbound",
        from_address="alice@example.com",
        to_addresses=[dom.domain],
        subject="hi",
        body_text="x",
        status="received",
        provider="ses",
    )
    async_session.add(inbound)
    await async_session.flush()
    att = EmailAttachment(
        email_id=inbound.id,
        filename="invoice.pdf",
        content_type="application/pdf",
        size_bytes=8,
        s3_key=f"attachments/{inbound.id}/x",
    )
    async_session.add(att)
    row = _queued_forward(org_id, dom.id, inbound.id)
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-2")
    s3 = AsyncMock()
    s3.fetch_raw.return_value = b"%PDF-1.4"

    await _worker(async_session, provider, s3).tick()

    kwargs = provider.send_email.await_args.kwargs
    assert kwargs["attachments"][0].filename == "invoice.pdf"
    assert kwargs["attachments"][0].payload == b"%PDF-1.4"


@pytest.mark.asyncio
async def test_provider_failure_marks_failed_with_reason(async_session):
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.side_effect = RuntimeError("ses down")

    await _worker(async_session, provider).tick()

    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "failed"
    assert refreshed.end_reason == "RuntimeError"


@pytest.mark.asyncio
async def test_tick_drains_multiple_rows(async_session):
    """The claim-one-per-transaction loop must still drain >1 row per tick."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    rows = [
        _queued_forward(org_id, dom.id, uuid.uuid4()),
        _queued_forward(org_id, dom.id, uuid.uuid4()),
    ]
    async_session.add_all(rows)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.side_effect = [
        ProviderSendResult(provider_message_id="ses-n1"),
        ProviderSendResult(provider_message_id="ses-n2"),
    ]

    processed = await _worker(async_session, provider).tick()
    assert processed == 2

    statuses = (
        (
            await async_session.execute(
                select(Email.status).where(Email.id.in_([r.id for r in rows]))
            )
        )
        .scalars()
        .all()
    )
    assert statuses == ["sent", "sent"]


@pytest.mark.asyncio
async def test_malformed_forwarded_from_marks_failed(async_session):
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = Email(
        organization_id=org_id,
        email_domain_id=dom.id,
        direction="outbound",
        from_address="noreply+acme@mail.hail.so",
        to_addresses=["ops@example.com"],
        subject="Fwd: hi",
        body_text="forwarded",
        status="queued",
        provider="ses",
        metadata_={"forwarded_from": "not-a-uuid", "forward_headers": {}},
    )
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    await _worker(async_session, provider).tick()

    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "failed"
    assert refreshed.end_reason == "ValueError"
    provider.send_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_s3_transient_failure_leaves_row_queued(async_session):
    """An S3 blip must not permanently fail deliverable mail — the row
    stays queued and the next tick retries."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound = Email(
        organization_id=org_id,
        email_domain_id=dom.id,
        direction="inbound",
        from_address="alice@example.com",
        to_addresses=[dom.domain],
        subject="hi",
        body_text="x",
        status="received",
        provider="ses",
    )
    async_session.add(inbound)
    await async_session.flush()
    async_session.add(
        EmailAttachment(
            email_id=inbound.id,
            filename="invoice.pdf",
            content_type="application/pdf",
            size_bytes=8,
            s3_key=f"attachments/{inbound.id}/x",
        )
    )
    row = _queued_forward(org_id, dom.id, inbound.id)
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    s3 = AsyncMock()
    s3.fetch_raw.side_effect = RuntimeError("s3 down")

    processed = await _worker(async_session, provider, s3).tick()
    assert processed == 0

    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "queued"
    provider.send_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_s3_missing_object_marks_failed(async_session):
    """NoSuchKey means the attachment is gone for good — fail the row
    instead of retrying forever."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound = Email(
        organization_id=org_id,
        email_domain_id=dom.id,
        direction="inbound",
        from_address="alice@example.com",
        to_addresses=[dom.domain],
        subject="hi",
        body_text="x",
        status="received",
        provider="ses",
    )
    async_session.add(inbound)
    await async_session.flush()
    async_session.add(
        EmailAttachment(
            email_id=inbound.id,
            filename="invoice.pdf",
            content_type="application/pdf",
            size_bytes=8,
            s3_key=f"attachments/{inbound.id}/x",
        )
    )
    row = _queued_forward(org_id, dom.id, inbound.id)
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    s3 = AsyncMock()
    s3.fetch_raw.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey"}}, "GetObject"
    )

    await _worker(async_session, provider, s3).tick()

    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "failed"
    assert refreshed.end_reason == "ClientError"
    provider.send_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_tick_ignores_direct_post_emails_queued_rows(async_session):
    """POST /emails rows (no metadata.forwarded_from) are sent inline by the
    route — the worker must never race it."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    direct = Email(
        organization_id=org_id,
        email_domain_id=dom.id,
        direction="outbound",
        from_address=dom.domain,
        to_addresses=["bob@example.com"],
        subject="direct",
        body_text="x",
        status="queued",
        provider="ses",
    )
    async_session.add(direct)
    await async_session.commit()

    provider = AsyncMock()
    processed = await _worker(async_session, provider).tick()
    assert processed == 0
    provider.send_email.assert_not_awaited()


def _queued_system_mail(org_id, domain_id):
    return Email(
        organization_id=org_id,
        email_domain_id=domain_id,
        direction="outbound",
        from_address="noreply+acme@mail.hail.so",
        to_addresses=["stranger@example.com"],
        subject="Confirm email forwarding from Hail",
        body_text="confirm",
        status="queued",
        provider="ses",
        metadata_={
            "system_kind": "forward_confirm",
            "forward_headers": {"Auto-Submitted": "auto-generated"},
        },
    )


@pytest.mark.asyncio
async def test_tick_sends_system_mail_without_metering(async_session):
    """Hail's own confirm/notice mail rides the forward worker but is never
    billed to the tenant and needs no inbound row for attachments."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_system_mail(org_id, dom.id)
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-9")
    usage = AsyncMock()

    processed = await _worker(async_session, provider, usage_callback=usage).tick()

    assert processed == 1
    usage.assert_not_awaited()
    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "sent"
    kwargs = provider.send_email.await_args.kwargs
    assert kwargs["headers"] == {"Auto-Submitted": "auto-generated"}
    assert kwargs["attachments"] is None


def _inbound(org_id, domain_id, metadata=None):
    return Email(
        organization_id=org_id,
        email_domain_id=domain_id,
        direction="inbound",
        from_address="alice@example.com",
        to_addresses=["alice+acme@mail.hail.so"],
        subject="hi",
        body_text="hello",
        status="received",
        provider="ses",
        metadata_=metadata or {},
    )


def _credit(org_id, cents):
    return AccountCredit(
        organization_id=org_id,
        kind="credit" if cents > 0 else "debit",
        channel="credit" if cents > 0 else "email",
        amount_cents=cents,
        source="test",
        ref=f"test:{uuid.uuid4()}",
    )


@pytest.mark.asyncio
async def test_forward_not_sent_when_unfunded_at_send(async_session):
    """Funded at ingest, balance spent to 0 before the worker runs: the forward
    is not sent, not metered, and ``insufficient_funds`` lands on the inbound
    row's ``suppressed_reasons`` the same way the ingest check stamps it."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound = _inbound(
        org_id, dom.id, metadata={"suppressed_reasons": ["forward_target_pending"]}
    )
    async_session.add(inbound)
    await async_session.flush()
    inbound_id = inbound.id
    row = _queued_forward(org_id, dom.id, inbound_id)
    async_session.add(row)
    # Credit at ingest, then spent before the send.
    async_session.add(_credit(org_id, 100))
    async_session.add(_credit(org_id, -100))
    await async_session.commit()

    provider = AsyncMock()
    usage = AsyncMock()

    processed = await _worker(
        async_session, provider, usage_callback=usage, funds_check=has_funds
    ).tick()

    assert processed == 1
    provider.send_email.assert_not_awaited()
    usage.assert_not_awaited()
    row_id = row.id
    async_session.expire_all()
    fwd = (
        await async_session.execute(select(Email).where(Email.id == row_id))
    ).scalar_one()
    assert fwd.status == "failed"
    assert fwd.end_reason == "insufficient_funds"
    assert fwd.failed_at is not None
    src = (
        await async_session.execute(select(Email).where(Email.id == inbound_id))
    ).scalar_one()
    assert src.metadata_["suppressed_reasons"] == [
        "forward_target_pending",
        "insufficient_funds",
    ]


@pytest.mark.asyncio
async def test_unfunded_stamp_is_not_repeated_for_two_targets(async_session):
    """Two forward rows of one inbound mail, both unfunded: the reason is
    listed once."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound = _inbound(org_id, dom.id)
    async_session.add(inbound)
    await async_session.flush()
    inbound_id = inbound.id
    async_session.add(_queued_forward(org_id, dom.id, inbound_id))
    async_session.add(_queued_forward(org_id, dom.id, inbound_id))
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/hook",
            secret_encrypted="hash",
            event_types=["email.received.suppressed"],
        )
    )
    await async_session.commit()

    provider = AsyncMock()
    processed = await _worker(async_session, provider, funds_check=has_funds).tick()

    assert processed == 2
    provider.send_email.assert_not_awaited()
    async_session.expire_all()
    src = (
        await async_session.execute(select(Email).where(Email.id == inbound_id))
    ).scalar_one()
    assert src.metadata_["suppressed_reasons"] == ["insufficient_funds"]
    # Same webhook the ingest check fires, once per mail, not per target.
    deliveries = (await async_session.execute(select(WebhookDelivery))).scalars().all()
    assert len(deliveries) == 1
    assert deliveries[0].event_type == "email.received.suppressed"
    assert deliveries[0].event_id == inbound_id
    assert deliveries[0].payload["data"]["reason"] == "insufficient_funds"
    assert deliveries[0].payload["data"]["email_domain"] == "alice+acme@mail.hail.so"


@pytest.mark.asyncio
async def test_unfunded_stamp_handles_json_null_reasons(async_session):
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound = _inbound(org_id, dom.id, metadata={"suppressed_reasons": None})
    async_session.add(inbound)
    await async_session.flush()
    inbound_id = inbound.id
    async_session.add(_queued_forward(org_id, dom.id, inbound_id))
    await async_session.commit()

    await _worker(async_session, AsyncMock(), funds_check=has_funds).tick()

    async_session.expire_all()
    src = (
        await async_session.execute(select(Email).where(Email.id == inbound_id))
    ).scalar_one()
    assert src.metadata_["suppressed_reasons"] == ["insufficient_funds"]


@pytest.mark.asyncio
async def test_forward_sent_when_funded_at_send(async_session):
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_forward(org_id, dom.id, uuid.uuid4())
    async_session.add(row)
    async_session.add(_credit(org_id, 100))
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-f")

    processed = await _worker(async_session, provider, funds_check=has_funds).tick()

    assert processed == 1
    provider.send_email.assert_awaited_once()
    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "sent"


@pytest.mark.asyncio
async def test_system_mail_skips_funds_check(async_session):
    """Hail's own mail is never billed, so a zero balance does not stop it."""
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    row = _queued_system_mail(org_id, dom.id)
    async_session.add(row)
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.return_value = ProviderSendResult(provider_message_id="ses-s")
    funds = AsyncMock(return_value=False)

    processed = await _worker(async_session, provider, funds_check=funds).tick()

    assert processed == 1
    funds.assert_not_awaited()
    refreshed = (
        await async_session.execute(select(Email).where(Email.id == row.id))
    ).scalar_one()
    assert refreshed.status == "sent"


@pytest.mark.asyncio
async def test_unfunded_record_failure_does_not_block_queue(async_session, monkeypatch):
    """If the webhook insert fails, the forward is still failed and the next
    row is still processed."""
    from hailhq.core import outbound_worker

    async def boom(*args, **kwargs):
        raise RuntimeError("fanout down")

    monkeypatch.setattr(outbound_worker, "fanout_email_event", boom)
    org_id = uuid.uuid4()
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    first, second = _inbound(org_id, dom.id), _inbound(org_id, dom.id)
    async_session.add_all([first, second])
    await async_session.flush()
    ids = [first.id, second.id]
    rows = [_queued_forward(org_id, dom.id, i) for i in ids]
    async_session.add_all(rows)
    await async_session.commit()
    row_ids = [r.id for r in rows]

    processed = await _worker(async_session, AsyncMock(), funds_check=has_funds).tick()

    assert processed == 2
    async_session.expire_all()
    fwds = (
        (await async_session.execute(select(Email).where(Email.id.in_(row_ids))))
        .scalars()
        .all()
    )
    assert {f.status for f in fwds} == {"failed"}
    assert {f.end_reason for f in fwds} == {"insufficient_funds"}
    # The webhook failure does not undo the stamp.
    srcs = (
        (await async_session.execute(select(Email).where(Email.id.in_(ids))))
        .scalars()
        .all()
    )
    assert [s.metadata_["suppressed_reasons"] for s in srcs] == [
        ["insufficient_funds"],
        ["insufficient_funds"],
    ]


@pytest.mark.asyncio
async def test_suspended_email_fails_forwards_and_drains_the_queue(async_session):
    """While a workspace's email is suspended its forwards fail with their own
    end reason and are never sent; the next workspace's forward and Hail's
    own system mail for the suspended one still go out in the same tick."""
    suspended, other = uuid.uuid4(), uuid.uuid4()
    async_session.add(
        ChannelSuspension(organization_id=suspended, channel="email", reason="test")
    )
    # A calls-only suspension does not stop email.
    async_session.add(
        ChannelSuspension(organization_id=other, channel="voice", reason="test")
    )
    dom, other_dom = _domain(suspended), _domain(other)
    other_dom.domain = "bob+acme@mail.hail.so"
    other_dom.local_prefix_workspace = "bob"
    async_session.add_all([dom, other_dom])
    await async_session.flush()
    blocked = _queued_forward(suspended, dom.id, uuid.uuid4())
    async_session.add(blocked)
    await async_session.flush()
    system = _queued_system_mail(suspended, dom.id)
    sent = _queued_forward(other, other_dom.id, uuid.uuid4())
    async_session.add_all([system, sent])
    await async_session.commit()

    provider = AsyncMock()
    provider.send_email.side_effect = [
        ProviderSendResult(provider_message_id="ses-1"),
        ProviderSendResult(provider_message_id="ses-2"),
    ]
    processed = await _worker(async_session, provider).tick()

    assert processed == 3
    rows = {
        r.id: r for r in (await async_session.execute(select(Email))).scalars().all()
    }
    assert rows[blocked.id].status == "failed"
    assert rows[blocked.id].end_reason == EMAIL_SUSPENDED
    assert rows[system.id].status == "sent"
    assert rows[sent.id].status == "sent"
    sent_to = [c.kwargs["organization_id"] for c in provider.send_email.await_args_list]
    assert sorted(map(str, sent_to)) == sorted([str(suspended), str(other)])


async def test_suspended_forward_marks_its_mail_and_fires_suppressed(async_session):
    """A forward held back by an email suspension is listed on its inbound
    mail and fires the same ``email.received.suppressed`` event as an unfunded
    one, once per mail, so the customer can see the mail was not forwarded."""
    org_id = uuid.uuid4()
    async_session.add(
        ChannelSuspension(organization_id=org_id, channel="email", reason="test")
    )
    dom = _domain(org_id)
    async_session.add(dom)
    await async_session.flush()
    inbound = _inbound(org_id, dom.id)
    async_session.add(inbound)
    await async_session.flush()
    inbound_id = inbound.id
    async_session.add(_queued_forward(org_id, dom.id, inbound_id))
    async_session.add(_queued_forward(org_id, dom.id, inbound_id))
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/hook",
            secret_encrypted="hash",
            event_types=["email.received.suppressed"],
        )
    )
    await async_session.commit()

    provider = AsyncMock()
    assert await _worker(async_session, provider).tick() == 2
    provider.send_email.assert_not_awaited()
    async_session.expire_all()
    src = (
        await async_session.execute(select(Email).where(Email.id == inbound_id))
    ).scalar_one()
    assert src.metadata_["suppressed_reasons"] == [EMAIL_SUSPENDED]
    deliveries = (await async_session.execute(select(WebhookDelivery))).scalars().all()
    assert [d.payload["data"]["reason"] for d in deliveries] == [EMAIL_SUSPENDED]
    assert deliveries[0].event_id == inbound_id
