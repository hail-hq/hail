"""Email inboxes: which agent answers mail to a named address on a domain."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.core import email_agent
from hailhq.core.email_ingest import ingest_inbound
from hailhq.core.email_sender import inbox_address, inbox_ref
from hailhq.core.models import (
    Agent,
    Email,
    EmailDomain,
    EmailInbox,
    OrganizationMember,
    User,
)
from hailhq.core.providers.email.inbound.base import InboundMessage
from hailhq.core.webhook_fanout import build_event_data
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

NOW = datetime(2026, 10, 31, tzinfo=timezone.utc)
BASE = "mail.hail.so"
HEAD = "amber-heron-42"
ADDRESS = f"{HEAD}+acme@{BASE}"
CUSTOM = "northgate.example"
MEMBER = "ada@example.com"
STRANGER = "sam.lee@example.net"


def _raw(*, to: str, cc: str | None = None, sender: str = MEMBER) -> bytes:
    lines = [
        f"From: {sender}",
        f"To: {to}",
        *([f"Cc: {cc}"] if cc else []),
        "Subject: Question",
        f"Message-ID: <{uuid.uuid4()}@example.com>",
        "",
        "Can you help?",
    ]
    return "\r\n".join(lines).encode()


def _message(recipients: list[str], sender: str = MEMBER) -> InboundMessage:
    return InboundMessage(
        provider_message_id=str(uuid.uuid4()),
        envelope_from=sender,
        envelope_recipients=recipients,
        raw_s3_bucket="b",
        raw_s3_key="raw/x",
        spam_verdict="PASS",
        virus_verdict="PASS",
        spf_verdict="PASS",
        dkim_verdict="PASS",
        dmarc_verdict="PASS",
        received_at=NOW,
    )


async def _agent(session, org, name: str) -> Agent:
    row = Agent(organization_id=org, name=name, system_prompt="Help.")
    session.add(row)
    await session.flush()
    return row


async def _seed(session, *, kind="hail_mail", domain_scope="members"):
    """A workspace with a member, a default agent on its address, and two
    email inboxes (support, billing) with their own agents."""
    org = uuid.uuid4()
    default = await _agent(session, org, "Front desk")
    support = await _agent(session, org, "Support")
    billing = await _agent(session, org, "Billing")
    if kind == "hail_mail":
        domain = EmailDomain(
            organization_id=org,
            kind="hail_mail",
            domain=ADDRESS,
            local_prefix_workspace=HEAD,
            local_prefix_name="acme",
            verification_status="verified",
            provider="ses",
            verified_at=NOW,
        )
    else:
        domain = EmailDomain(
            organization_id=org,
            kind="custom",
            domain=CUSTOM,
            verification_status="verified",
            provider="ses",
            verified_at=NOW,
            inbound_enabled=True,
            sends_enabled=True,
        )
    domain.email_agent_id = default.id
    domain.email_agent_scope = domain_scope
    session.add(domain)
    await session.flush()
    inboxes = {}
    for name, agent in (("support", support), ("billing", billing)):
        inboxes[name] = EmailInbox(
            organization_id=org,
            email_domain_id=domain.id,
            local_part=name,
            email_agent_id=agent.id,
        )
        session.add(inboxes[name])
    uid = uuid.uuid4()
    session.add(
        User(id=uid, name="Ada", email=MEMBER, email_verified=True, created_at=NOW)
    )
    session.add(
        OrganizationMember(
            id=uuid.uuid4(),
            user_id=uid,
            organization_id=org,
            role="member",
            created_at=NOW,
        )
    )
    await session.commit()
    agents = {"default": default, "support": support, "billing": billing}
    return domain, agents, inboxes


async def _ingest(
    session, *, to: str, cc: str | None = None, sender: str = MEMBER, fanout=None
) -> list[Email]:
    s3 = AsyncMock()
    s3.fetch_raw.return_value = _raw(to=to, cc=cc, sender=sender)
    recipients = [to] + ([cc] if cc else [])
    result = await ingest_inbound(
        session,
        message=_message(recipients, sender),
        s3=s3,
        hail_mail_base_domain=BASE,
        funds_check=AsyncMock(return_value=True),
        fanout=fanout,
        org_rate_per_hour=10_000,
    )
    rows = []
    for email_id in result.email_ids:
        row = await session.get(Email, email_id)
        await session.refresh(row)
        rows.append(row)
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("to", "expected"),
    [
        (f"{HEAD}+support@{BASE}", "support"),
        (f"{HEAD.upper()}+Support@{BASE.upper()}", "support"),
        (f"{HEAD}+billing+promo@{BASE}", "billing"),
        (f"{HEAD}+nobody@{BASE}", None),
        (ADDRESS, None),
        (f"{HEAD}@{BASE}", None),
    ],
)
async def test_hail_mail_tail_picks_the_email_inbox(async_session, to, expected):
    _, agents, inboxes = await _seed(async_session)
    [row] = await _ingest(async_session, to=to)
    want = inboxes[expected].id if expected else None
    assert row.email_inbox_id == want
    assert row.agent_id == agents[expected or "default"].id
    assert row.agent_reply_state == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("to", "expected"),
    [
        (f"support@{CUSTOM}", "support"),
        (f"Billing@{CUSTOM.upper()}", "billing"),
        (f"billing+refunds@{CUSTOM}", "billing"),
        (f"hello@{CUSTOM}", None),
    ],
)
async def test_custom_local_part_picks_the_email_inbox(async_session, to, expected):
    _, agents, inboxes = await _seed(async_session, kind="custom")
    [row] = await _ingest(async_session, to=to)
    assert row.email_inbox_id == (inboxes[expected].id if expected else None)
    assert row.agent_id == agents[expected or "default"].id


@pytest.mark.asyncio
async def test_email_inbox_without_agent_falls_back_to_the_default(async_session):
    _, agents, inboxes = await _seed(async_session)
    await async_session.execute(delete(Agent).where(Agent.id == agents["support"].id))
    await async_session.commit()
    await async_session.refresh(inboxes["support"])
    assert inboxes["support"].email_agent_id is None
    [row] = await _ingest(async_session, to=f"{HEAD}+support@{BASE}")
    # The email inbox is still recorded: replies come from its address.
    assert row.email_inbox_id == inboxes["support"].id
    assert row.agent_id == agents["default"].id
    route, agent = await email_agent.routed_agent(async_session, row)
    assert agent.id == agents["default"].id
    assert not route.by_inbox
    assert route.reply_from == f"{HEAD}+support@{BASE}"


@pytest.mark.asyncio
async def test_to_comes_before_cc_and_one_row_is_stored(async_session):
    _, agents, inboxes = await _seed(async_session)
    [row] = await _ingest(
        async_session, to=f"{HEAD}+billing@{BASE}", cc=f"{HEAD}+support@{BASE}"
    )
    assert row.email_inbox_id == inboxes["billing"].id
    assert row.agent_id == agents["billing"].id
    count = await async_session.scalar(select(func.count(Email.id)))
    assert count == 1


@pytest.mark.asyncio
async def test_an_email_inbox_in_cc_wins_over_the_plain_address_in_to(async_session):
    _, agents, inboxes = await _seed(async_session)
    [row] = await _ingest(async_session, to=ADDRESS, cc=f"{HEAD}+support@{BASE}")
    assert row.email_inbox_id == inboxes["support"].id
    assert row.agent_id == agents["support"].id


async def _ingest_envelope(session, *, to: str, recipients: list[str]) -> Email:
    s3 = AsyncMock()
    s3.fetch_raw.return_value = _raw(to=to)
    result = await ingest_inbound(
        session,
        message=_message(recipients),
        s3=s3,
        hail_mail_base_domain=BASE,
        funds_check=AsyncMock(return_value=True),
        org_rate_per_hour=10_000,
    )
    [email_id] = result.email_ids
    row = await session.get(Email, email_id)
    await session.refresh(row)
    return row


@pytest.mark.asyncio
async def test_a_bcc_email_inbox_comes_from_the_envelope(async_session):
    _, agents, inboxes = await _seed(async_session)
    row = await _ingest_envelope(
        async_session, to=STRANGER, recipients=[f"{HEAD}+support@{BASE}"]
    )
    assert row.email_inbox_id == inboxes["support"].id
    assert row.agent_id == agents["support"].id


@pytest.mark.asyncio
async def test_an_email_inbox_only_in_the_headers_is_not_picked(async_session):
    await _seed(async_session)
    row = await _ingest_envelope(
        async_session, to=f"{HEAD}+support@{BASE}", recipients=[ADDRESS]
    )
    assert row.email_inbox_id is None


@pytest.mark.asyncio
async def test_scope_comes_from_the_email_inbox(async_session):
    # The domain answers members only; the support email inbox answers anyone.
    _, _agents, inboxes = await _seed(async_session)
    inboxes["support"].email_agent_scope = "anyone"
    await async_session.commit()
    [to_support] = await _ingest(
        async_session, to=f"{HEAD}+support@{BASE}", sender=STRANGER
    )
    assert to_support.agent_reply_state == "pending"
    [to_address] = await _ingest(async_session, to=ADDRESS, sender=STRANGER)
    assert to_address.agent_reply_state == "skipped"
    assert to_address.metadata_["agent_skip_reason"] == "sender_not_member"


@pytest.mark.asyncio
async def test_a_members_email_inbox_refuses_a_stranger_on_an_open_domain(
    async_session,
):
    _, agents, _ = await _seed(async_session, domain_scope="anyone")
    [row] = await _ingest(async_session, to=f"{HEAD}+billing@{BASE}", sender=STRANGER)
    assert row.agent_id == agents["billing"].id
    assert row.agent_reply_state == "skipped"
    assert row.metadata_["agent_skip_reason"] == "sender_not_member"


@pytest.mark.asyncio
async def test_an_agent_reply_to_an_email_inbox_gets_no_reply(async_session):
    """Two email inboxes of one custom domain never answer each other: every
    agent reply carries Auto-Submitted, which ingest skips."""
    await _seed(async_session, kind="custom", domain_scope="anyone")
    s3 = AsyncMock()
    raw = _raw(to=f"billing@{CUSTOM}", sender=f"support@{CUSTOM}")
    s3.fetch_raw.return_value = raw.replace(
        b"Subject:", b"Auto-Submitted: auto-replied\r\nSubject:"
    )
    result = await ingest_inbound(
        async_session,
        message=_message([f"billing@{CUSTOM}"], f"support@{CUSTOM}"),
        s3=s3,
        hail_mail_base_domain=BASE,
        funds_check=AsyncMock(return_value=True),
        org_rate_per_hour=10_000,
    )
    row = await async_session.get(Email, result.email_ids[0])
    await async_session.refresh(row)
    assert row.agent_reply_state == "skipped"
    assert row.metadata_["agent_skip_reason"] == "auto_generated"


@pytest.mark.asyncio
async def test_reply_from_is_the_address_the_mail_came_to(async_session):
    _domain, _, _inboxes = await _seed(async_session)
    [row] = await _ingest(async_session, to=f"{HEAD}+support@{BASE}")
    route, _ = await email_agent.routed_agent(async_session, row)
    assert route.reply_from == f"{HEAD}+support@{BASE}"
    [plain] = await _ingest(async_session, to=f"{HEAD}+nobody@{BASE}")
    route, _ = await email_agent.routed_agent(async_session, plain)
    assert route.reply_from == ADDRESS
    custom, _, _custom_inboxes = await _seed(async_session, kind="custom")
    assert inbox_address(custom, "support") == f"support@{CUSTOM}"


@pytest.mark.asyncio
async def test_claim_carries_the_email_inbox_route(async_session):
    _, agents, inboxes = await _seed(async_session)
    await _ingest(async_session, to=f"{HEAD}+billing@{BASE}")
    claimed = await email_agent.claim_pending_reply(async_session)
    assert claimed is not None
    assert claimed.agent.id == agents["billing"].id
    assert claimed.route.inbox.id == inboxes["billing"].id
    assert claimed.route.reply_from == f"{HEAD}+billing@{BASE}"


@pytest.mark.asyncio
async def test_webhook_payload_names_the_email_inbox(async_session):
    domain, _, inboxes = await _seed(async_session)
    fanout = AsyncMock(return_value=1)
    await _ingest(async_session, to=f"{HEAD}+support@{BASE}", fanout=fanout)
    data = fanout.call_args.kwargs["data"]
    assert data["email_inbox"] == {
        "id": str(inboxes["support"].id),
        "name": "support",
        "address": f"{HEAD}+support@{BASE}",
    }
    assert data["email_inbox"] == inbox_ref(domain, inboxes["support"])
    assert (
        build_event_data(
            email_id="x",
            direction="inbound",
            from_address=MEMBER,
            to_addresses=[ADDRESS],
            subject="",
            message_id=None,
            in_reply_to=None,
            spam_verdict=None,
            virus_verdict=None,
            spf_verdict=None,
            dkim_verdict=None,
            dmarc_verdict=None,
            raw_url=None,
            attachments=[],
        )["email_inbox"]
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["Upper", "-dash", "a" * 21, "other-org"])
async def test_email_inbox_rows_keep_their_rules(async_session, bad):
    domain, _, _ = await _seed(async_session)
    org = domain.organization_id
    async_session.add(
        EmailInbox(
            # Another organization cannot hang an email inbox on this domain.
            organization_id=uuid.uuid4() if bad == "other-org" else org,
            email_domain_id=domain.id,
            local_part=bad,
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.flush()
