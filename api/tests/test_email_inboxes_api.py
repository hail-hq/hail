"""Email inboxes over the API: create, list, change, delete, plan limits, and
sending from an email inbox address."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from hailhq.core.config import settings
from hailhq.core.models import Agent, Email, EmailDomain, EmailInbox, OrganizationPlan
from hailhq.core.plans import EMAIL_INBOXES
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

BASE = "mail.hail.so"


@pytest.fixture(autouse=True)
def _base_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", BASE)


def _auth(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


def _billing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")


async def _address(client: httpx.AsyncClient, plain: str) -> dict:
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "northgate",
            "local_prefix_name": "team",
        },
        headers=_auth(plain),
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _agent(
    session: AsyncSession, org: uuid.UUID, *, email_enabled=True, status="live"
) -> Agent:
    row = Agent(
        organization_id=org,
        name=f"Support {uuid.uuid4().hex[:6]}",
        system_prompt="Help.",
        email_enabled=email_enabled,
        status=status,
    )
    session.add(row)
    await session.commit()
    return row


async def _plan(session: AsyncSession, org: uuid.UUID, tier: str) -> None:
    now = datetime.now(timezone.utc)
    session.add(
        OrganizationPlan(
            organization_id=org,
            tier=tier,
            step_hours=10,
            billing_interval="month",
            status="active",
            stripe_customer_id="cus_test",
            stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
            started_at=now,
            current_period_end=now + timedelta(days=30),
        )
    )
    await session.commit()


async def _fill(session: AsyncSession, org: uuid.UUID, domain_id: str, n: int) -> None:
    """``n`` email inboxes written straight to the database."""
    for i in range(n):
        session.add(
            EmailInbox(
                organization_id=org,
                email_domain_id=uuid.UUID(domain_id),
                local_part=f"box-{i}",
            )
        )
    await session.commit()


async def _create(client, plain, domain_id, name, **body) -> httpx.Response:
    return await client.post(
        f"/email-domains/{domain_id}/inboxes",
        json={"name": name, **body},
        headers=_auth(plain),
    )


async def test_create_list_change_and_delete(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    agent = await _agent(async_session, org, email_enabled=False)

    created = await _create(
        client, plain, domain["id"], "Support", agent_id=str(agent.id)
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "support"
    assert body["address"] == f"northgate+support@{BASE}"
    assert body["agent_id"] == str(agent.id)
    assert body["agent_scope"] == "members"
    assert body["email_domain_id"] == domain["id"]
    # The agent's first address turns its Email on.
    await async_session.refresh(agent)
    assert agent.email_enabled is True

    listed = await client.get(
        f"/email-domains/{domain['id']}/inboxes", headers=_auth(plain)
    )
    assert listed.status_code == 200
    assert [i["name"] for i in listed.json()["items"]] == ["support"]

    patched = await client.patch(
        f"/email-inboxes/{body['id']}",
        json={"name": "help", "agent_scope": "anyone"},
        headers=_auth(plain),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["address"] == f"northgate+help@{BASE}"
    assert patched.json()["agent_scope"] == "anyone"

    # A new agent starts at members; null clears it.
    other = await _agent(async_session, org)
    moved = await client.patch(
        f"/email-inboxes/{body['id']}",
        json={"agent_id": str(other.id)},
        headers=_auth(plain),
    )
    assert moved.json()["agent_scope"] == "members"
    cleared = await client.patch(
        f"/email-inboxes/{body['id']}", json={"agent_id": None}, headers=_auth(plain)
    )
    assert cleared.json()["agent_id"] is None

    deleted = await client.delete(f"/email-inboxes/{body['id']}", headers=_auth(plain))
    assert deleted.status_code == 204
    listed = await client.get(
        f"/email-domains/{domain['id']}/inboxes", headers=_auth(plain)
    )
    assert listed.json()["items"] == []


async def test_custom_domain_email_inbox_address(
    client: httpx.AsyncClient, org_and_key: tuple
) -> None:
    _, _, plain = org_and_key
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "northgate.example"},
        headers=_auth(plain),
    )
    resp = await _create(client, plain, created.json()["id"], "billing")
    assert resp.status_code == 201, resp.text
    assert resp.json()["address"] == "billing@northgate.example"


async def test_agent_rules_match_the_domain_route(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    paused = await _agent(async_session, org, status="paused")
    resp = await _create(
        client, plain, domain["id"], "support", agent_id=str(paused.id)
    )
    assert resp.status_code == 422
    resp = await _create(
        client, plain, domain["id"], "support", agent_id=str(uuid.uuid4())
    )
    assert resp.status_code == 404
    # A pending custom domain: no agent until it is verified.
    custom = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "pending.example"},
        headers=_auth(plain),
    )
    live = await _agent(async_session, org)
    resp = await _create(
        client, plain, custom.json()["id"], "support", agent_id=str(live.id)
    )
    assert resp.status_code == 422
    assert "verify" in resp.text


async def test_another_workspace_sees_nothing(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    _org, _, plain = org_and_key
    domain = await _address(client, plain)
    inbox = (await _create(client, plain, domain["id"], "support")).json()
    _, _, other_plain = await insert_org_and_key(
        async_session, org_name="Globex", org_slug="globex"
    )
    other = _auth(other_plain)
    assert (
        await client.get(f"/email-domains/{domain['id']}/inboxes", headers=other)
    ).status_code == 404
    assert (
        await client.post(
            f"/email-domains/{domain['id']}/inboxes",
            json={"name": "sales"},
            headers=other,
        )
    ).status_code == 404
    assert (
        await client.patch(
            f"/email-inboxes/{inbox['id']}", json={"name": "x"}, headers=other
        )
    ).status_code == 404
    assert (
        await client.delete(f"/email-inboxes/{inbox['id']}", headers=other)
    ).status_code == 404
    # Nor can this workspace route an email inbox to the other's agent.
    foreign = await _agent(async_session, uuid.uuid4())
    resp = await client.patch(
        f"/email-inboxes/{inbox['id']}",
        json={"agent_id": str(foreign.id)},
        headers=_auth(plain),
    )
    assert resp.status_code == 404


async def test_names_clash_with_the_address_name_both_ways(
    client: httpx.AsyncClient, org_and_key: tuple
) -> None:
    _, _, plain = org_and_key
    domain = await _address(client, plain)
    # The address's own name is not an email inbox name.
    resp = await _create(client, plain, domain["id"], "team")
    assert resp.status_code == 409
    resp = await _create(client, plain, domain["id"], "support")
    assert resp.status_code == 201
    # Two email inboxes of one domain never share a name.
    assert (await _create(client, plain, domain["id"], "support")).status_code == 409
    # The address editor cannot take an email inbox's name.
    resp = await client.patch(
        f"/email-domains/{domain['id']}",
        json={"local_prefix_name": "support"},
        headers=_auth(plain),
    )
    assert resp.status_code == 409
    assert "email inbox" in resp.text


async def test_pay_as_you_go_limit(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _billing_on(monkeypatch)
    _, _, plain = org_and_key
    domain = await _address(client, plain)
    limit = EMAIL_INBOXES["pay_as_you_go"]
    for i in range(limit):
        assert (
            await _create(client, plain, domain["id"], f"box-{i}")
        ).status_code == 201
    resp = await _create(client, plain, domain["id"], "one-more")
    assert resp.status_code == 403
    assert str(limit) in resp.text and "bigger plan" in resp.text


async def test_pro_limit_counts_every_domain(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _billing_on(monkeypatch)
    org, _, plain = org_and_key
    await _plan(async_session, org, "pro")
    domain = await _address(client, plain)
    custom = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "northgate.example"},
        headers=_auth(plain),
    )
    limit = EMAIL_INBOXES["pro"]
    await _fill(async_session, org, domain["id"], limit - 1)
    assert (
        await _create(client, plain, custom.json()["id"], "last")
    ).status_code == 201
    resp = await _create(client, plain, custom.json()["id"], "over")
    assert resp.status_code == 403


async def test_a_downgrade_keeps_email_inboxes_and_blocks_new_ones(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _billing_on(monkeypatch)
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    over = EMAIL_INBOXES["pay_as_you_go"] + 2
    await _fill(async_session, org, domain["id"], over)
    listed = await client.get(
        f"/email-domains/{domain['id']}/inboxes", headers=_auth(plain)
    )
    assert len(listed.json()["items"]) == over
    assert (await _create(client, plain, domain["id"], "new")).status_code == 403
    # Existing ones still change.
    first = listed.json()["items"][0]["id"]
    resp = await client.patch(
        f"/email-inboxes/{first}", json={"name": "renamed"}, headers=_auth(plain)
    )
    assert resp.status_code == 200


async def test_self_host_has_no_limit(
    client: httpx.AsyncClient, org_and_key: tuple
) -> None:
    _, _, plain = org_and_key
    domain = await _address(client, plain)
    for i in range(EMAIL_INBOXES["pay_as_you_go"] + 1):
        assert (
            await _create(client, plain, domain["id"], f"box-{i}")
        ).status_code == 201


async def _send(client, plain, sender) -> httpx.Response:
    return await client.post(
        "/emails",
        json={
            "from": sender,
            "to": ["sam.lee@example.com"],
            "subject": "hi",
            "body_text": "body",
            "recipient_consent": True,
        },
        headers=_auth(plain),
    )


async def test_send_from_an_email_inbox_address(
    client: httpx.AsyncClient, org_and_key: tuple, email_mock
) -> None:
    _, _, plain = org_and_key
    domain = await _address(client, plain)
    await _create(client, plain, domain["id"], "support")
    ok = await _send(client, plain, f"northgate+support@{BASE}")
    assert ok.status_code == 201, ok.text
    assert ok.json()["from_address"] == f"northgate+support@{BASE}"
    assert ok.json()["email_domain_id"] == domain["id"]
    # A +name nobody created, or more after it, is refused as before.
    assert (await _send(client, plain, f"northgate+nobody@{BASE}")).status_code == 422
    assert (
        await _send(client, plain, f"northgate+support+x@{BASE}")
    ).status_code == 422
    assert (
        await _send(client, plain, "northgate+support@other.example")
    ).status_code == 422


async def test_email_object_names_its_email_inbox(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    inbox = (await _create(client, plain, domain["id"], "support")).json()
    rows = []
    for inbox_id in (uuid.UUID(inbox["id"]), None):
        row = Email(
            organization_id=org,
            email_domain_id=uuid.UUID(domain["id"]),
            email_domain_kind="hail_mail",
            email_inbox_id=inbox_id,
            direction="inbound",
            from_address="sam.lee@example.com",
            to_addresses=[inbox["address"]],
            subject="Question",
            body_text="Hi",
            status="received",
            provider="ses",
        )
        async_session.add(row)
        rows.append(row)
    await async_session.commit()
    got = await client.get(f"/emails/{rows[0].id}", headers=_auth(plain))
    assert got.json()["email_inbox"] == {
        "id": inbox["id"],
        "name": "support",
        "address": f"northgate+support@{BASE}",
    }
    got = await client.get(f"/emails/{rows[1].id}", headers=_auth(plain))
    assert got.json()["email_inbox"] is None
    # Deleting the email inbox keeps its mail.
    await client.delete(f"/email-inboxes/{inbox['id']}", headers=_auth(plain))
    got = await client.get(f"/emails/{rows[0].id}", headers=_auth(plain))
    assert got.status_code == 200 and got.json()["email_inbox"] is None


async def test_domain_delete_takes_its_email_inboxes(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    _, _, plain = org_and_key
    custom = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "northgate.example"},
        headers=_auth(plain),
    )
    await _create(client, plain, custom.json()["id"], "support")
    resp = await client.delete(
        f"/email-domains/{custom.json()['id']}", headers=_auth(plain)
    )
    assert resp.status_code == 204
    assert await async_session.get(EmailDomain, uuid.UUID(custom.json()["id"])) is None
