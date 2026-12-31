"""A new agent gets its own email inbox, named after it (POST /agents)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.api.main import app
from hailhq.api.routes import email_inboxes
from hailhq.api.routes.email_inboxes import _numbered, inbox_name_for
from hailhq.core import email_agent
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.email_ingest import ingest_inbound
from hailhq.core.hail_mail import OPERATOR_MAILBOXES, ROLE_MAILBOXES
from hailhq.core.models import (
    AuditLog,
    Email,
    EmailDomain,
    EmailInbox,
)
from hailhq.core.plans import EMAIL_INBOXES
from hailhq.core.providers.email.inbound.base import InboundMessage
from hailhq.core.schemas import EmailInboxCreate
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

BASE = "mail.hail.so"


@pytest.fixture(autouse=True)
def _base_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", BASE)


def _auth(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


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


async def _create(client: httpx.AsyncClient, plain: str, name: str, **fields) -> dict:
    resp = await client.post(
        "/agents",
        json={"name": name, "system_prompt": "Help.", **fields},
        headers=_auth(plain),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _inboxes(session: AsyncSession, org: uuid.UUID) -> list[EmailInbox]:
    rows = await session.execute(
        select(EmailInbox)
        .where(EmailInbox.organization_id == org)
        .order_by(EmailInbox.created_at, EmailInbox.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Front Desk", "front-desk"),
        ("FRONT   desk", "front-desk"),
        # Accents fold to their letter.
        ("  Réception (appels entrants)  ", "reception-appels-ent"),
        ("Señor Ångström Çelik", "senor-angstrom-celik"),
        ("Straße Æble Øst Łódź", "strasse-aeble-ost-lo"),
        # Punctuation, brackets, dots, quotes, slashes: one '-' a run, none at
        # either end.
        ("Support -- 24/7!", "support-24-7"),
        ("..sales..team..", "sales-team"),
        ("Dr. O'Neil & Sons, Inc.", "dr-oneil-sons-inc"),
        ("Müller’s Café", "mullers-cafe"),
        ("a@b.example <x>", "a-b-example-x"),
        ("name+tag", "name-tag"),
        ("under_score\ttab\nline", "under-score-tab-line"),
        ("-leading and trailing-", "leading-and-trailing"),
        # Cut at 20 characters, never ending on '-'.
        ("A very long agent name indeed", "a-very-long-agent-na"),
        ("Nineteen characters - x", "nineteen-characters"),
        ("7", "7"),
        # Other scripts are written in Latin letters.
        ("Анна Support", "anna-support"),
        ("Поддержка", "podderzhka"),
        ("Υποστήριξη", "ypostirixi"),
        ("الدعم", "ldm"),
        ("受付", "shoufu"),
        ("営業 2", "yingye-2"),
        ("サポート", "sapoto"),
        ("고객 지원", "gogaeg-jiwon"),
        # A symbol or emoji is never a word.
        ("🤖 Robot", "robot"),
        # No letter or digit: a plain name.
        ("🤖✨", "agent"),
        ("---", "agent"),
        ("   ", "agent"),
        ("", "agent"),
    ],
)
def test_inbox_name_is_the_agent_name_as_an_address(name: str, expected: str) -> None:
    got = inbox_name_for(name)
    assert got == expected
    # What the create route stores for this name: the same rule, one place.
    assert EmailInboxCreate(name=got).name == got


@pytest.mark.parametrize("n", [2, 9, 10, 99, 100])
def test_a_numbered_name_is_still_a_valid_name(n: int) -> None:
    for base in ("a", "front-desk", "a-very-long-agent-na", "nineteen-characters"):
        name = _numbered(base, n)
        assert name.endswith(f"-{n}") and EmailInboxCreate(name=name).name == name


async def test_new_agent_gets_an_email_inbox_named_after_it(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    agent = await _create(client, plain, "Front Desk")

    (inbox,) = await _inboxes(async_session, org)
    assert inbox.local_part == "front-desk"
    assert str(inbox.email_domain_id) == domain["id"]
    assert str(inbox.email_agent_id) == agent["id"]
    # Anyone may write to it.
    assert inbox.email_agent_scope == "anyone"
    assert agent["email_enabled"] is True
    listed = await client.get(
        f"/email-domains/{domain['id']}/inboxes", headers=_auth(plain)
    )
    assert [i["address"] for i in listed.json()["items"]] == [
        f"northgate+front-desk@{BASE}"
    ]
    actions = (
        await async_session.execute(
            select(AuditLog.action).where(
                AuditLog.organization_id == org, AuditLog.resource_id == inbox.id
            )
        )
    ).scalars()
    assert list(actions) == ["email_inbox.create"]
    # One made by hand keeps the route's own default.
    by_hand = await client.post(
        f"/email-domains/{domain['id']}/inboxes",
        json={"name": "billing"},
        headers=_auth(plain),
    )
    assert by_hand.json()["agent_scope"] == "members"


async def _audit_rows(session: AsyncSession, resource_id: uuid.UUID) -> list:
    rows = await session.execute(
        select(AuditLog.action, AuditLog.payload, AuditLog.resource_type).where(
            AuditLog.resource_id == resource_id
        )
    )
    return sorted(rows.all(), key=lambda r: r.action)


async def test_the_audit_log_has_the_lines_of_an_email_inbox_made_by_hand(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "hail")
    org, _, plain = org_and_key
    # Made with the agent, on an address made with the agent.
    first = await _create(client, plain, "Front Desk")
    (inbox,) = await _inboxes(async_session, org)
    (made,) = await _audit_rows(async_session, inbox.id)
    assert (made.action, made.resource_type) == ("email_inbox.create", "email_inbox")
    assert made.payload == {
        "email_domain_id": str(inbox.email_domain_id),
        "name": "front-desk",
        "agent_id": first["id"],
        "agent_scope": "anyone",
        "with_agent": True,
    }
    (address,) = await _audit_rows(async_session, inbox.email_domain_id)
    assert address.action == "email_domain.create"
    assert address.payload["kind"] == "hail_mail" and address.payload["with_agent"]

    # Taken over by the next agent of that name: the line of a change.
    gone = await client.delete(f"/agents/{first['id']}", headers=_auth(plain))
    assert gone.status_code == 204, gone.text
    second = await _create(client, plain, "Front Desk")
    assert [i["id"] for i in second["email_inboxes"]] == [str(inbox.id)]
    _, taken = await _audit_rows(async_session, inbox.id)
    assert taken.action == "email_inbox.patch"
    assert taken.payload == {**made.payload, "agent_id": second["id"]}
    # The address was there: no second line for it.
    assert len(await _audit_rows(async_session, inbox.email_domain_id)) == 1

    # None made: no line.
    off = await _create(client, plain, "Billing", email_enabled=False)
    lines = await async_session.execute(
        select(AuditLog.action).where(
            AuditLog.organization_id == org,
            AuditLog.action.like("email_inbox.%"),
        )
    )
    assert sorted(lines.scalars()) == ["email_inbox.create", "email_inbox.patch"]
    assert off["email_inboxes"] == []


async def test_an_address_made_for_an_agent_that_got_no_email_inbox_is_logged(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "hail")
    monkeypatch.setattr(email_inboxes, "_limit_reached", AsyncMock(return_value=3))
    org, _, plain = org_and_key
    agent = await _create(client, plain, "Front Desk")
    assert agent["no_email_inbox_reason"] == "plan_limit"
    assert await _inboxes(async_session, org) == []
    lines = await async_session.execute(
        select(AuditLog.action, AuditLog.payload).where(
            AuditLog.organization_id == org,
            AuditLog.action.like("email_%"),
        )
    )
    ((action, payload),) = lines.all()
    assert action == "email_domain.create"
    assert payload["kind"] == "hail_mail" and payload["with_agent"] is True


async def test_a_taken_name_gets_a_number(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    # Agent names differ, their names as an address do not.
    for name in ("Front Desk", "Front-Desk", "Front. Desk"):
        await _create(client, plain, name)
    # The address's own name is never an email inbox name.
    await _create(client, plain, "Team")

    names = [i.local_part for i in await _inboxes(async_session, org)]
    assert names == ["front-desk", "front-desk-2", "front-desk-3", "team-2"]


async def test_a_long_taken_name_keeps_room_for_its_number(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    for name in ("A very long agent name indeed", "A very long agent name in fact"):
        await _create(client, plain, name)

    names = [i.local_part for i in await _inboxes(async_session, org)]
    assert names == ["a-very-long-agent-na", "a-very-long-agent-2"]


async def test_email_turned_off_makes_no_email_inbox(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    agent = await _create(client, plain, "Front Desk", email_enabled=False)

    assert agent["email_enabled"] is False
    assert await _inboxes(async_session, org) == []


async def test_an_agent_created_paused_gets_its_email_inbox_too(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    agent = await _create(client, plain, "Front Desk", status="paused")

    (inbox,) = await _inboxes(async_session, org)
    assert str(inbox.email_agent_id) == agent["id"]
    assert [i["address"] for i in agent["email_inboxes"]] == [
        f"northgate+front-desk@{BASE}"
    ]


async def test_a_workspace_with_no_address_gets_one_with_its_first_agent(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "hail")
    org, _, plain = org_and_key
    agent = await _create(client, plain, "Front Desk")

    (inbox,) = await _inboxes(async_session, org)
    sd = await async_session.get(EmailDomain, inbox.email_domain_id)
    assert sd.kind == "hail_mail" and sd.organization_id == org
    assert agent["no_email_inbox_reason"] is None
    (made,) = agent["email_inboxes"]
    assert made["id"] == str(inbox.id)
    assert made["address"].endswith(f"+front-desk@{BASE}")
    # The next agent uses the same address.
    await _create(client, plain, "Billing")
    assert {i.email_domain_id for i in await _inboxes(async_session, org)} == {sd.id}


async def test_no_address_for_the_deployment_still_makes_the_agent(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "")
    org, _, plain = org_and_key
    agent = await _create(client, plain, "Front Desk")

    assert agent["email_inboxes"] == []
    assert agent["no_email_inbox_reason"] == "unavailable"
    assert await _inboxes(async_session, org) == []


async def test_the_response_says_which_address_the_agent_got(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    agent = await _create(client, plain, "Front Desk")
    (inbox,) = await _inboxes(async_session, org)

    want = [
        {
            "id": str(inbox.id),
            "address": f"northgate+front-desk@{BASE}",
            "agent_scope": "anyone",
        }
    ]
    assert agent["email_inboxes"] == want
    assert agent["no_email_inbox_reason"] is None
    got = await client.get(f"/agents/{agent['id']}", headers=_auth(plain))
    assert got.json()["email_inboxes"] == want
    listed = await client.get("/agents", headers=_auth(plain))
    assert listed.json()["items"][0]["email_inboxes"] == want
    off = await _create(client, plain, "Billing", email_enabled=False)
    assert off["email_inboxes"] == []
    assert off["no_email_inbox_reason"] == "email_off"
    # Only the create response carries the reason.
    got = await client.get(f"/agents/{off['id']}", headers=_auth(plain))
    assert got.json()["no_email_inbox_reason"] is None


async def test_at_the_plan_limit_the_agent_is_made_without_one(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    org, _, plain = org_and_key
    await _address(client, plain)
    limit = EMAIL_INBOXES["pay_as_you_go"]
    made = [await _create(client, plain, f"Agent {i}") for i in range(limit + 1)]

    assert len(await _inboxes(async_session, org)) == limit
    assert [a["no_email_inbox_reason"] for a in made] == [None] * limit + ["plan_limit"]
    assert made[-1]["email_inboxes"] == []


async def test_the_workspaces_own_domain_comes_first(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    # Not ready for an agent: not verified, or inbound off.
    async_session.add_all(
        [
            EmailDomain(organization_id=org, kind="custom", domain="pending.test"),
            EmailDomain(
                organization_id=org,
                kind="custom",
                domain="sendonly.test",
                verification_status="verified",
            ),
        ]
    )
    await async_session.commit()
    await _create(client, plain, "Front Desk")
    own = EmailDomain(
        organization_id=org,
        kind="custom",
        domain="northgate.test",
        verification_status="verified",
        inbound_enabled=True,
    )
    async_session.add(own)
    await async_session.commit()
    await _create(client, plain, "Billing")

    first, second = await _inboxes(async_session, org)
    assert first.email_domain_id != own.id and first.local_part == "front-desk"
    assert (second.email_domain_id, second.local_part) == (own.id, "billing")


async def test_a_name_an_email_inbox_already_has_gets_a_number(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    other = await _create(client, plain, "Billing")
    made = await client.post(
        f"/email-domains/{domain['id']}/inboxes",
        json={"name": "front-desk", "agent_id": other["id"]},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    agent = await _create(client, plain, "Front Desk")

    by_name = {i.local_part: i for i in await _inboxes(async_session, org)}
    assert sorted(by_name) == ["billing", "front-desk", "front-desk-2"]
    assert str(by_name["front-desk"].email_agent_id) == other["id"]
    assert str(by_name["front-desk-2"].email_agent_id) == agent["id"]


async def test_a_renamed_agent_keeps_its_address_and_the_old_name_stays_taken(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    first = await _create(client, plain, "Front Desk")
    renamed = await client.patch(
        f"/agents/{first['id']}", json={"name": "Reception"}, headers=_auth(plain)
    )
    assert renamed.status_code == 200, renamed.text
    second = await _create(client, plain, "Front Desk")

    by_agent = {
        str(i.email_agent_id): i.local_part for i in await _inboxes(async_session, org)
    }
    assert by_agent == {first["id"]: "front-desk", second["id"]: "front-desk-2"}


async def test_an_email_inbox_left_with_no_agent_goes_to_the_next_agent_of_that_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also at the plan's count: taking over an email inbox adds none."""
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    org, _, plain = org_and_key
    await _address(client, plain)
    made = [
        await _create(client, plain, f"Agent {i}")
        for i in range(EMAIL_INBOXES["pay_as_you_go"])
    ]
    gone = await client.delete(f"/agents/{made[0]['id']}", headers=_auth(plain))
    assert gone.status_code == 204, gone.text
    again = await _create(client, plain, "Agent 0")

    by_name = {i.local_part: i for i in await _inboxes(async_session, org)}
    assert sorted(by_name) == ["agent-0", "agent-1", "agent-2"]
    assert str(by_name["agent-0"].email_agent_id) == again["id"]
    assert again["no_email_inbox_reason"] is None
    assert [i["id"] for i in again["email_inboxes"]] == [str(by_name["agent-0"].id)]
    actions = (
        await async_session.execute(
            select(AuditLog.action).where(AuditLog.resource_id == by_name["agent-0"].id)
        )
    ).scalars()
    assert sorted(actions) == ["email_inbox.create", "email_inbox.patch"]


async def test_a_taken_over_email_inbox_keeps_who_it_answers(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    # Made by hand, with no agent: it answers members only.
    made = await client.post(
        f"/email-domains/{domain['id']}/inboxes",
        json={"name": "front-desk"},
        headers=_auth(plain),
    )
    assert made.status_code == 201 and made.json()["agent_scope"] == "members"
    agent = await _create(client, plain, "Front Desk")

    (inbox,) = await _inboxes(async_session, org)
    assert str(inbox.email_agent_id) == agent["id"]
    assert inbox.email_agent_scope == "members"
    assert agent["email_inboxes"] == [
        {
            "id": made.json()["id"],
            "address": f"northgate+front-desk@{BASE}",
            "agent_scope": "members",
        }
    ]


async def test_a_paused_agent_takes_over_no_email_inbox(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    """Mail to an email inbox with no agent goes to the domain's agent; a
    paused agent on it would stop the replies."""
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    made = await client.post(
        f"/email-domains/{domain['id']}/inboxes",
        json={"name": "front-desk"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    agent = await _create(client, plain, "Front Desk", status="paused")

    by_name = {i.local_part: i for i in await _inboxes(async_session, org)}
    assert by_name["front-desk"].email_agent_id is None
    assert str(by_name["front-desk-2"].email_agent_id) == agent["id"]


async def test_a_workspace_address_made_at_the_same_moment_is_used(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first send or the workspace's setup writes the hail-mail address
    without the lock held here: the agent still gets its email inbox on it."""
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "hail")
    org, _, plain = org_and_key
    real = email_inboxes.new_hail_mail_row

    def racing(organization_id):
        row = real(organization_id)
        clash = real(organization_id)

        async def insert():
            async with session_factory() as other:
                other.add(clash)
                await other.commit()

        racing.task = asyncio.ensure_future(insert())
        return row

    monkeypatch.setattr(email_inboxes, "new_hail_mail_row", racing)
    real_flush = AsyncSession.flush

    async def flush_after_race(self, *args, **kwargs):
        task = getattr(racing, "task", None)
        if task is not None:
            racing.task = None
            await task
        return await real_flush(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "flush", flush_after_race)
    agent = await _create(client, plain, "Front Desk")

    assert agent["no_email_inbox_reason"] is None
    (inbox,) = await _inboxes(async_session, org)
    assert str(inbox.email_agent_id) == agent["id"]


async def test_only_the_agents_own_name_is_taken_over(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    await _create(client, plain, "Front Desk")
    # Made by hand with no agent: the domain's agent answers it.
    made = await client.post(
        f"/email-domains/{domain['id']}/inboxes",
        json={"name": "front-desk-2"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    agent = await _create(client, plain, "Front-Desk")

    by_name = {i.local_part: i for i in await _inboxes(async_session, org)}
    assert by_name["front-desk-2"].email_agent_id is None
    assert str(by_name["front-desk-3"].email_agent_id) == agent["id"]


async def test_an_email_inbox_that_has_an_agent_is_never_taken_over(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    org, _, plain = org_and_key
    domain = await _address(client, plain)
    other = await _create(client, plain, "Billing")
    made = await client.post(
        f"/email-domains/{domain['id']}/inboxes",
        json={"name": "front-desk", "agent_id": other["id"], "agent_scope": "members"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    await _create(client, plain, "Front Desk")

    by_name = {i.local_part: i for i in await _inboxes(async_session, org)}
    assert str(by_name["front-desk"].email_agent_id) == other["id"]
    assert by_name["front-desk"].email_agent_scope == "members"
    assert "front-desk-2" in by_name


async def _own_domain(session: AsyncSession, org: uuid.UUID) -> EmailDomain:
    own = EmailDomain(
        organization_id=org,
        kind="custom",
        domain="northgate.test",
        verification_status="verified",
        inbound_enabled=True,
    )
    session.add(own)
    await session.commit()
    return own


@pytest.mark.parametrize("own_domain", [True, False])
async def test_an_agent_never_gets_a_domain_operators_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    own_domain: bool,
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)
    if own_domain:
        await _own_domain(async_session, org)
    for name in ("Postmaster", "Abuse", "Admin", "Mailer Daemon", "Support", "Sales"):
        await _create(client, plain, name)

    names = [i.local_part for i in await _inboxes(async_session, org)]
    assert names == [
        "postmaster-2",
        "abuse-2",
        "admin-2",
        "mailer-daemon-2",
        # Names a business answers under are the agent's.
        "support",
        "sales",
    ]
    assert not set(names) & OPERATOR_MAILBOXES


def test_operator_names_are_role_names() -> None:
    assert OPERATOR_MAILBOXES < ROLE_MAILBOXES
    assert {"postmaster", "abuse", "admin", "hostmaster", "webmaster"} <= (
        OPERATOR_MAILBOXES
    )


async def test_an_error_making_the_email_inbox_never_stops_the_agent(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)

    async def broken(db, agent):
        # Fails after writing, like a row the database refuses.
        db.add(
            EmailInbox(
                organization_id=org,
                email_domain_id=uuid.uuid4(),
                local_part="x",
                email_agent_id=agent.id,
            )
        )
        await db.flush()

    monkeypatch.setattr(email_inboxes, "_new_agent_inbox", broken)
    agent = await _create(client, plain, "Front Desk")

    got = await client.get(f"/agents/{agent['id']}", headers=_auth(plain))
    assert got.status_code == 200 and got.json()["name"] == "Front Desk"
    assert agent["no_email_inbox_reason"] == "unavailable"
    assert await _inboxes(async_session, org) == []


async def test_agents_made_at_the_same_moment_each_get_their_own(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    session_factory,
) -> None:
    org, _, plain = org_and_key
    await _address(client, plain)

    async def per_request_session():
        async with session_factory() as s:
            yield s

    saved = app.dependency_overrides[get_session]
    app.dependency_overrides[get_session] = per_request_session
    try:
        # Different agents, one name as an address.
        names = ["Front Desk", "Front-Desk", "Front. Desk", "front_desk", "FRONT DESK!"]
        made = await asyncio.gather(*(_create(client, plain, n) for n in names))
    finally:
        app.dependency_overrides[get_session] = saved

    inboxes = await _inboxes(async_session, org)
    assert sorted(i.local_part for i in inboxes) == [
        "front-desk",
        "front-desk-2",
        "front-desk-3",
        "front-desk-4",
        "front-desk-5",
    ]
    assert {str(i.email_agent_id) for i in inboxes} == {a["id"] for a in made}


async def test_mail_to_the_new_address_is_answered_by_the_new_agent(
    client: httpx.AsyncClient, org_and_key: tuple, async_session: AsyncSession
) -> None:
    """Create the agent over the API, then deliver a real inbound message to
    its address: the stored email names the email inbox, and the reply queue
    hands it to that agent. The sender is a stranger to the workspace."""
    org, _, plain = org_and_key
    await _address(client, plain)
    other = await _create(client, plain, "Billing")
    agent = await _create(client, plain, "Réception (appels entrants)")
    listed = await client.get(f"/agents/{agent['id']}", headers=_auth(plain))
    assert listed.json()["email_enabled"] is True
    to = f"northgate+reception-appels-ent@{BASE}"
    now = datetime.now(timezone.utc)
    # Not a member of the workspace: a new agent's email inbox answers anyone.
    sender = "sam.lee@example.net"
    raw = "\r\n".join(
        [
            f"From: {sender}",
            f"To: {to}",
            "Subject: Question",
            f"Message-ID: <{uuid.uuid4()}@example.com>",
            "",
            "Can you help?",
        ]
    ).encode()
    s3 = AsyncMock()
    s3.fetch_raw.return_value = raw
    result = await ingest_inbound(
        async_session,
        message=InboundMessage(
            provider_message_id=str(uuid.uuid4()),
            envelope_from=sender,
            envelope_recipients=[to],
            raw_s3_bucket="b",
            raw_s3_key="raw/x",
            spam_verdict="PASS",
            virus_verdict="PASS",
            spf_verdict="PASS",
            dkim_verdict="PASS",
            dmarc_verdict="PASS",
            received_at=now,
        ),
        s3=s3,
        hail_mail_base_domain=BASE,
        funds_check=AsyncMock(return_value=True),
        fanout=None,
        org_rate_per_hour=10_000,
    )
    (email_id,) = result.email_ids
    row = await async_session.get(Email, email_id)
    (inbox,) = [
        i for i in await _inboxes(async_session, org) if i.local_part != "billing"
    ]
    assert row.email_inbox_id == inbox.id

    claimed = await email_agent.claim_pending_reply(async_session)
    assert claimed is not None
    assert str(claimed.agent.id) == agent["id"] != other["id"]
    assert claimed.route.reply_from == to
