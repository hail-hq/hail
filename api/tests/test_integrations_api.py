"""Public routes for integrations: /v1/integrations. Nango is faked."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from hailhq.api.routes import integrations
from hailhq.api.routes.integrations import NOT_READY
from hailhq.core import plans
from hailhq.core.config import settings
from hailhq.core.integrations import catalog, highlevel, nango
from hailhq.core.integrations.store import (
    Person,
    _with_contact,
    conversation_person,
    delete_org_connections,
    usable_connection,
)
from hailhq.core.models import (
    Contact,
    Email,
    IntegrationConnection,
    OrganizationPlan,
)
from hailhq.core.testing.fixtures import seed_member
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key


def _auth(plain: str) -> dict:
    return {"Authorization": f"Bearer {plain}"}


class FakeNango:
    def __init__(self) -> None:
        self.tags: dict[str, str] = {}
        self.deleted: list[tuple[str, str]] = []
        self.sessions: list[list[str]] = []
        # Nango integrations staff have not set up yet. The refusal below is
        # Nango's answer, word for word.
        self.missing: set[str] = set()
        self.sign_in_params: dict[str, str] | None = None

    async def create_connect_session(self, org, keys, params=None):
        self.sessions.append(keys)
        self.sign_in_params = params
        if self.missing & set(keys):
            raise nango.NangoError(
                400,
                "invalid_body",
                body={
                    "error": {
                        "code": "invalid_body",
                        "errors": [
                            {
                                "code": "custom",
                                "message": "Integration does not exist",
                                "path": ["allowed_integrations", "0"],
                            }
                        ],
                    }
                },
            )
        return nango.ConnectSession(
            token="nango_cs_test",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )

    async def get_connection(self, connection_id, key):
        if connection_id == "missing":
            raise nango.NangoError(404, "not found")
        return nango.NangoConnection(
            connection_id=connection_id,
            provider_config_key=key,
            tags=self.tags,
            connection_config={"subdomain": "acme"},
        )

    async def delete_connection(self, connection_id, key):
        self.deleted.append((connection_id, key))

    async def list_org_connections(self, org):
        # A sign-in whose save never happened, still tagged with the org.
        return [("orphan-1", "zendesk")]


@pytest.fixture
def fake_nango(monkeypatch: pytest.MonkeyPatch) -> FakeNango:
    fake = FakeNango()
    monkeypatch.setattr(settings, "nango_secret_key", "sk-test")
    monkeypatch.setattr(settings, "highlevel_app_id", "app-1")
    monkeypatch.setattr(highlevel, "_sign_ins", {})
    monkeypatch.setattr(highlevel, "_tokens", {})
    monkeypatch.setattr(nango, "_ready", {})
    for name in (
        "create_connect_session",
        "get_connection",
        "delete_connection",
        "list_org_connections",
    ):
        monkeypatch.setattr(nango, name, getattr(fake, name))
    return fake


async def _connect(client, plain, fake, org, connection_id="conn-1", key="zendesk"):
    fake.tags = {"organization_id": str(org)}
    return await client.post(
        "/integrations/zendesk/connections",
        json={"connection_id": connection_id, "integration_key": key},
        headers=_auth(plain),
    )


async def test_catalog_shows_nothing_until_a_name_is_typed(
    client: httpx.AsyncClient, org_and_key: tuple, fake_nango: FakeNango
) -> None:
    _org, _key, plain = org_and_key
    empty = await client.get("/integrations/catalog", headers=_auth(plain))
    assert empty.status_code == 200 and empty.json() == {"items": []}
    found = await client.get("/integrations/catalog?q=zen", headers=_auth(plain))
    assert [i["id"] for i in found.json()["items"]] == ["zendesk"]
    assert found.json()["items"][0]["connected"] is False


async def test_connect_and_list_and_disconnect(
    client: httpx.AsyncClient, org_and_key: tuple, fake_nango: FakeNango
) -> None:
    org, _key, plain = org_and_key
    session = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert session.status_code == 201, session.text
    assert session.json()["token"] == "nango_cs_test"
    assert session.headers["cache-control"] == "no-store"
    assert fake_nango.sessions == [["zendesk", "zendesk-api-key"]]

    made = await _connect(client, plain, fake_nango, org, key="zendesk-api-key")
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["account"] == "acme" and body["auth_method"] == "api_token"
    assert set(body["tools"]) == {
        "zendesk_find_tickets",
        "zendesk_create_ticket",
        "zendesk_update_ticket",
    }

    listed = await client.get("/integrations/connections", headers=_auth(plain))
    assert [c["id"] for c in listed.json()["items"]] == [body["id"]]
    found = await client.get("/integrations/catalog?q=zendesk", headers=_auth(plain))
    assert found.json()["items"][0]["connected"] is True

    gone = await client.delete(
        f"/integrations/connections/{body['id']}", headers=_auth(plain)
    )
    assert gone.status_code == 204
    assert fake_nango.deleted == [("conn-1", "zendesk-api-key")]
    listed = await client.get("/integrations/connections", headers=_auth(plain))
    assert listed.json()["items"] == []


async def test_a_connection_of_another_workspace_is_refused(
    client: httpx.AsyncClient, org_and_key: tuple, fake_nango: FakeNango
) -> None:
    _org, _key, plain = org_and_key
    # Nango says the connection carries another workspace's tag.
    resp = await _connect(client, plain, fake_nango, uuid4())
    assert resp.status_code == 422
    missing = await client.post(
        "/integrations/zendesk/connections",
        json={"connection_id": "missing", "integration_key": "zendesk"},
        headers=_auth(plain),
    )
    assert missing.status_code == 422
    unknown_key = await client.post(
        "/integrations/zendesk/connections",
        json={"connection_id": "conn-1", "integration_key": "salesforce"},
        headers=_auth(plain),
    )
    assert unknown_key.status_code == 422


async def test_connecting_again_replaces_the_old_connection(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
) -> None:
    org, _key, plain = org_and_key
    first = await _connect(client, plain, fake_nango, org, "conn-1")
    second = await _connect(client, plain, fake_nango, org, "conn-2", "zendesk")
    assert first.status_code == second.status_code == 201
    assert fake_nango.deleted == [("conn-1", "zendesk")]
    rows = (
        (
            await async_session.execute(
                select(IntegrationConnection).where(
                    IntegrationConnection.organization_id == org
                )
            )
        )
        .scalars()
        .all()
    )
    assert [r.nango_connection_id for r in rows] == ["conn-2"]


async def test_connections_are_workspace_scoped(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
) -> None:
    org, _key, plain = org_and_key
    made = (await _connect(client, plain, fake_nango, org)).json()
    _other, _k, other_plain = await insert_org_and_key(async_session)
    listed = await client.get("/integrations/connections", headers=_auth(other_plain))
    assert listed.json()["items"] == []
    gone = await client.delete(
        f"/integrations/connections/{made['id']}", headers=_auth(other_plain)
    )
    assert gone.status_code == 404


async def test_routes_503_without_nango(
    client: httpx.AsyncClient, org_and_key: tuple, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "nango_secret_key", "")
    _org, _key, plain = org_and_key
    resp = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert resp.status_code == 503


async def test_unknown_provider_is_404(
    client: httpx.AsyncClient, org_and_key: tuple, fake_nango: FakeNango
) -> None:
    _org, _key, plain = org_and_key
    resp = await client.post(
        "/integrations/salesforce/connect-session", headers=_auth(plain)
    )
    assert resp.status_code == 404


async def test_new_connection_needs_a_pro_plan(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
    monkeypatch,
) -> None:
    """With billing on, pay as you go cannot connect; Pro can."""
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    org, _key, plain = org_and_key
    resp = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert resp.status_code == 403 and "Pro" in resp.text
    now = datetime.now(timezone.utc)
    async_session.add(
        OrganizationPlan(
            organization_id=org,
            tier="pro",
            step_hours=10,
            billing_interval="month",
            status="active",
            stripe_customer_id="cus_test",
            stripe_subscription_id=f"sub_{uuid4().hex}",
            started_at=now,
            current_period_end=now + timedelta(days=30),
        )
    )
    await async_session.commit()
    resp = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert resp.status_code == 201, resp.text


async def test_agents_turn_on_zendesk_tools_in_their_own_list(
    client: httpx.AsyncClient, org_and_key: tuple
) -> None:
    """integration_tools is apart from tools, so `tools: null` (every
    built-in tool) stays null when Zendesk is turned on."""
    _org, _key, plain = org_and_key
    resp = await client.post(
        "/agents",
        json={
            "name": "Support",
            "system_prompt": "Help callers.",
            "integration_tools": ["zendesk_find_tickets", "zendesk_find_tickets"],
        },
        headers=_auth(plain),
    )
    assert resp.status_code == 201, resp.text
    agent = resp.json()
    assert agent["tools"] is None
    assert agent["integration_tools"] == ["zendesk_find_tickets"]
    url = f"/agents/{agent['id']}"
    patched = await client.patch(
        url, json={"integration_tools": ["zendesk_create_ticket"]}, headers=_auth(plain)
    )
    assert patched.json()["integration_tools"] == ["zendesk_create_ticket"]
    kept = await client.patch(url, json={"name": "Help desk"}, headers=_auth(plain))
    assert kept.json()["integration_tools"] == ["zendesk_create_ticket"]
    bad = await client.patch(
        url, json={"integration_tools": ["send_sms"]}, headers=_auth(plain)
    )
    assert bad.status_code == 422
    in_tools = await client.patch(
        url, json={"tools": ["zendesk_find_tickets"]}, headers=_auth(plain)
    )
    assert in_tools.status_code == 422


async def test_disconnect_without_the_sign_in_service_keeps_the_row(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch,
) -> None:
    """The row is the only pointer to the stored sign-in: never drop it
    while the sign-in cannot be deleted."""
    org, _key, plain = org_and_key
    made = (await _connect(client, plain, fake_nango, org)).json()
    monkeypatch.setattr(settings, "nango_secret_key", "")

    async def not_set_up(*_a):
        raise nango.NangoNotConfigured("off")

    monkeypatch.setattr(nango, "delete_connection", not_set_up)
    gone = await client.delete(
        f"/integrations/connections/{made['id']}", headers=_auth(plain)
    )
    assert gone.status_code == 503
    listed = await client.get("/integrations/connections", headers=_auth(plain))
    assert [c["id"] for c in listed.json()["items"]] == [made["id"]]


async def test_reconnect_keeps_the_new_connection_when_the_old_delete_fails(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch,
) -> None:
    org, _key, plain = org_and_key
    first = (await _connect(client, plain, fake_nango, org, "conn-1")).json()

    async def down(*_a):
        raise nango.NangoError(0, "ConnectTimeout")

    monkeypatch.setattr(nango, "delete_connection", down)
    second = await _connect(client, plain, fake_nango, org, "conn-2")
    assert second.status_code == 201, second.text
    assert second.json()["id"] == first["id"]  # same row, new sign-in


async def test_unverified_email_sender_is_nobody(async_session: AsyncSession) -> None:
    org = uuid4()
    rows = []
    for verified in (False, True):
        email = Email(
            organization_id=org,
            direction="inbound",
            status="received",
            from_address="sam.lee@example.com",
            to_addresses=["support@example.com"],
            subject="Order",
            body_text="Where is my order?",
            from_verified=verified,
        )
        async_session.add(email)
        rows.append(email)
    await async_session.commit()
    forged = await conversation_person(async_session, org, "email", rows[0].id)
    real = await conversation_person(async_session, org, "email", rows[1].id)
    assert not forged.known and forged.unverified_email
    assert real.email == "sam.lee@example.com"


async def test_a_workspace_contact_adds_the_other_detail(
    async_session: AsyncSession,
) -> None:
    """The workspace's contact with both a phone and an email adds the
    other detail as ``linked``. Another workspace's contact, or an
    unverified sender, adds nothing."""
    org, other = uuid4(), uuid4()
    async_session.add_all(
        [
            Contact(
                organization_id=org,
                name="Sam Lee",
                phone_e164="+14155550100",
                email="sam.lee@example.com",
            ),
            Contact(
                organization_id=other,
                name="Not Sam",
                phone_e164="+14155550199",
                email="pat.kim@example.com",
            ),
        ]
    )
    rows = []
    for sender, verified in (
        ("Sam.Lee@example.com", True),
        ("sam.lee@example.com", False),
        ("pat.kim@example.com", True),
    ):
        email = Email(
            organization_id=org,
            direction="inbound",
            status="received",
            from_address=sender,
            to_addresses=["support@example.com"],
            subject="Order",
            body_text="Where is my order?",
            from_verified=verified,
        )
        async_session.add(email)
        rows.append(email)
    await async_session.commit()
    linked = await conversation_person(async_session, org, "email", rows[0].id)
    assert linked.linked == "+14155550100" and linked.phone is None
    assert linked.email == "Sam.Lee@example.com" and linked.name == "Sam Lee"
    unverified = await conversation_person(async_session, org, "email", rows[1].id)
    assert unverified.linked is None and unverified.unverified_email
    elsewhere = await conversation_person(async_session, org, "email", rows[2].id)
    assert elsewhere.linked is None


async def test_anyone_on_the_contact_list_is_linked(
    async_session: AsyncSession, org_and_key: tuple
) -> None:
    """A team member (any role) links like a saved contact, both ways. A
    saved contact with the same phone but no email disagrees: no link."""
    org = org_and_key[0]
    await seed_member(
        async_session,
        org,
        name="Sam Lee",
        email="Sam.Lee@example.com",
        phone="+14155550123",
    )
    caller = await _with_contact(async_session, org, Person(phone="+14155550123"))
    assert caller.linked == "sam.lee@example.com" and caller.name == "Sam Lee"
    sender = await _with_contact(
        async_session, org, Person(email="sam.lee@example.com")
    )
    assert sender.linked == "+14155550123"
    async_session.add(
        Contact(organization_id=org, name="Sam", phone_e164="+14155550123")
    )
    await async_session.commit()
    caller = await _with_contact(async_session, org, Person(phone="+14155550123"))
    assert caller.linked is None and caller.name is None
    # One saved contact with a phone and no email: no link, but its name.
    async_session.add(
        Contact(organization_id=org, name="Pat Kim", phone_e164="+14155550199")
    )
    await async_session.commit()
    pat = await _with_contact(async_session, org, Person(phone="+14155550199"))
    assert pat.linked is None and pat.name == "Pat Kim"


async def test_closed_workspaces_lose_their_connections(
    org_and_key: tuple,
    fake_nango: FakeNango,
    client: httpx.AsyncClient,
    async_session: AsyncSession,
) -> None:
    from hailhq.core.integrations.closing import delete_closed_org_connections
    from hailhq.core.models import OrgClosure

    org, _key, plain = org_and_key
    await _connect(client, plain, fake_nango, org, "conn-1")
    now = datetime.now(timezone.utc)
    assert await delete_closed_org_connections(async_session, now) == 0
    async_session.add(
        OrgClosure(organization_id=org, closed_at=now, source="hail_website")
    )
    await async_session.commit()
    assert await delete_closed_org_connections(async_session, now) == 1
    assert fake_nango.deleted == [("orphan-1", "zendesk"), ("conn-1", "zendesk")]


async def test_a_save_on_a_plan_without_integrations_drops_the_sign_in(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    org, _key, plain = org_and_key
    resp = await _connect(client, plain, fake_nango, org, "conn-9")
    assert resp.status_code == 403
    assert fake_nango.deleted == [("conn-9", "zendesk")]


async def test_a_calendar_connection_shows_its_email_address(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A calendar has no subdomain: Hail reads the account's email address
    through the new sign-in, and the agent gets the calendar's two tools."""
    org, _key, plain = org_and_key
    asked: list[tuple[str, str]] = []

    async def proxy(method, path, *, connection_id, integration_key, **_):
        asked.append((path, integration_key))
        return {"email": "front@example.com"}

    async def no_subdomain(connection_id, key):
        return nango.NangoConnection(connection_id, key, fake_nango.tags, {})

    monkeypatch.setattr(nango, "proxy", proxy)
    monkeypatch.setattr(nango, "get_connection", no_subdomain)
    session = await client.post(
        "/integrations/google_calendar/connect-session", headers=_auth(plain)
    )
    assert session.status_code == 201, session.text
    assert fake_nango.sessions == [["google-calendar"]]
    fake_nango.tags = {"organization_id": str(org)}
    made = await client.post(
        "/integrations/google_calendar/connections",
        json={"connection_id": "cal-1", "integration_key": "google-calendar"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["account"] == "front@example.com"
    assert asked == [("/oauth2/v2/userinfo", "google-calendar")]
    assert set(body["tools"]) == {
        "google_calendar_find_times",
        "google_calendar_book",
    }


async def test_a_crm_sign_in_for_one_business_account(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It saves with the account's id and name and the four tools, and every
    request goes out with the sign-in itself."""
    org, _key, plain = org_and_key

    async def proxy(_method, path, *, headers=None, **_):
        assert (path, headers) == ("/locations/loc-1", {"Version": "v4"})
        return {"location": {"name": "Northgate Dental"}}

    async def connection(connection_id, key):
        config = {"companyId": "co-1", "locationId": "loc-1"}
        return nango.NangoConnection(connection_id, key, fake_nango.tags, config)

    monkeypatch.setattr(nango, "proxy", proxy)
    monkeypatch.setattr(nango, "get_connection", connection)
    fake_nango.tags = {"organization_id": str(org)}
    made = await client.post(
        "/integrations/highlevel/connections",
        json={"connection_id": "crm-2", "integration_key": "highlevel"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["account"] == "Northgate Dental"
    assert (body["account_id"], body["needs_account"]) == ("loc-1", False)
    assert set(body["tools"]) == {
        "highlevel_find_contact",
        "highlevel_add_note",
        "highlevel_find_times",
        "highlevel_book",
    }


class FakeAgency:
    """An agency's sign-in, with the app on ``places``."""

    def __init__(self, places: dict[str, str]) -> None:
        self.places = places
        self.down = False
        self.uninstalled: list[dict] = []
        self.uninstall_error: Exception | None = None

    async def __call__(
        self, method, path, *, params=None, json=None, form=None, headers=None, **_
    ):
        if path == "/oauth/installed-locations":
            assert (params["companyId"], params["appId"]) == ("co-1", "app-1")
            if self.down:
                raise nango.NangoError(503, "down")
            return {
                "items": [
                    {"_id": k, "name": v, "address": f"{k} Main St"}
                    for k, v in self.places.items()
                ],
                "pagination": {"hasNextPage": False},
            }
        if path == "/oauth/location-token":
            return {"access_token": f"t-{form['locationId']}", "expires_in": 86400}
        if (method, path) == ("DELETE", "/marketplace/app/app-1/installations"):
            assert headers["Authorization"] == f"Bearer t-{json['locationId']}"
            if self.uninstall_error:
                raise self.uninstall_error
            self.uninstalled.append(json)
            return {"success": True}
        raise AssertionError(path)


@pytest.fixture
def agency(fake_nango: FakeNango, monkeypatch: pytest.MonkeyPatch) -> FakeAgency:
    fake = FakeAgency({"loc-2": "Northgate Dental", "loc-1": "Harbor Cleaning"})

    async def connection(connection_id, key):
        return nango.NangoConnection(
            connection_id, key, fake_nango.tags, {"companyId": "co-1"}
        )

    monkeypatch.setattr(nango, "proxy", fake)
    monkeypatch.setattr(nango, "get_connection", connection)
    monkeypatch.setattr(integrations, "DETAILS_POLL_SECONDS", 0.01)
    return fake


async def _sign_in_crm(client, plain, fake_nango, org, connection_id="crm-1"):
    fake_nango.tags = {"organization_id": str(org)}
    return await client.post(
        "/integrations/highlevel/connections",
        json={"connection_id": connection_id, "integration_key": "highlevel"},
        headers=_auth(plain),
    )


async def test_an_agency_with_one_account_needs_no_pick(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
) -> None:
    org, _key, plain = org_and_key
    agency.places = {"loc-1": "Harbor Cleaning"}
    made = await _sign_in_crm(client, plain, fake_nango, org)
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["account"], body["account_id"]) == ("Harbor Cleaning", "loc-1")
    assert body["needs_account"] is False


@pytest.mark.parametrize("alone", [1, 3])
async def test_an_account_installed_first_is_not_taken_for_the_only_one(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    monkeypatch: pytest.MonkeyPatch,
    alone: int,
) -> None:
    """The CRM installs the app on the ticked accounts one after another: the
    first is alone for ``alone`` looks."""
    org, _key, plain = org_and_key
    looks = 0

    async def installing(method, path, **kwargs):
        nonlocal looks
        looks += 1
        agency.places = {"loc-1": "Harbor Cleaning"}
        if looks > alone:
            agency.places["loc-2"] = "Northgate Dental"
        return await agency(method, path, **kwargs)

    monkeypatch.setattr(nango, "proxy", installing)
    body = (await _sign_in_crm(client, plain, fake_nango, org)).json()
    assert (body["account_id"], body["needs_account"]) == (None, True)


async def test_slow_account_reads_end_within_the_save_limit(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The console waits on the save: the looks at the accounts stop at one
    time limit. One account read before time ran out may not be the only
    one, so the customer picks it."""
    org, _key, plain = org_and_key
    looks = 0

    async def slow(method, path, **kwargs):
        nonlocal looks
        looks += 1
        if looks > 1:
            await asyncio.sleep(10)
        return await agency(method, path, **kwargs)

    monkeypatch.setattr(nango, "proxy", slow)
    monkeypatch.setattr(integrations, "ACCOUNT_LOOKS_SECONDS", 0.2)
    agency.places = {"loc-1": "Harbor Cleaning"}
    made = await _sign_in_crm(client, plain, fake_nango, org)
    assert made.status_code == 201, made.text
    assert (made.json()["account_id"], made.json()["needs_account"]) == (None, True)


async def test_a_failed_later_look_keeps_the_sign_in(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The accounts were read once: a later look that fails never deletes the
    sign-in, and the customer picks the account."""
    org, _key, plain = org_and_key
    looks = 0

    async def flaky(method, path, **kwargs):
        nonlocal looks
        looks += 1
        if looks > 1:
            raise nango.NangoError(503, "down")
        return await agency(method, path, **kwargs)

    monkeypatch.setattr(nango, "proxy", flaky)
    made = await _sign_in_crm(client, plain, fake_nango, org)
    assert made.status_code == 201, made.text
    assert (made.json()["account_id"], made.json()["needs_account"]) == (None, True)


async def test_a_save_sent_twice_keeps_the_saved_sign_in(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
) -> None:
    org, _key, plain = org_and_key
    assert (await _sign_in_crm(client, plain, fake_nango, org)).status_code == 201
    agency.down = True
    again = await _sign_in_crm(client, plain, fake_nango, org)
    assert again.status_code == 502
    assert fake_nango.deleted == []


async def test_an_agency_with_several_accounts_picks_one(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    async_session: AsyncSession,
) -> None:
    """The tools stay off until the pick, only an account of the sign-in is
    taken, and a reconnect stays in the picked one."""
    org, _key, plain = org_and_key
    body = (await _sign_in_crm(client, plain, fake_nango, org)).json()
    assert (body["account"], body["account_id"]) == ("", None)
    assert body["needs_account"] is True
    assert await usable_connection(async_session, org, "highlevel") is None
    url = f"/integrations/connections/{body['id']}"
    listed = await client.get(f"{url}/accounts", headers=_auth(plain))
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == [
        {"id": "loc-1", "name": "Harbor Cleaning", "detail": "loc-1 Main St"},
        {"id": "loc-2", "name": "Northgate Dental", "detail": "loc-2 Main St"},
    ]
    other = await client.patch(url, json={"account_id": "loc-9"}, headers=_auth(plain))
    assert other.status_code == 422
    picked = await client.patch(url, json={"account_id": "loc-2"}, headers=_auth(plain))
    assert picked.status_code == 200, picked.text
    assert picked.json()["account"] == "Northgate Dental"
    assert picked.json()["needs_account"] is False
    async_session.expire_all()
    usable = await usable_connection(async_session, org, "highlevel")
    assert usable is not None and usable.account_id == "loc-2"

    again = (await _sign_in_crm(client, plain, fake_nango, org, "crm-2")).json()
    assert (again["account"], again["account_id"]) == ("Northgate Dental", "loc-2")
    # A reconnect replaces the sign-in; the app stays installed.
    assert agency.uninstalled == []
    del agency.places["loc-2"]
    agency.places["loc-3"] = "Riverside Studio"
    gone = (await _sign_in_crm(client, plain, fake_nango, org, "crm-3")).json()
    assert (gone["account"], gone["needs_account"]) == ("", True)


async def test_an_agency_sign_in_with_no_account_is_dropped(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
) -> None:
    org, _key, plain = org_and_key
    agency.places = {}
    refused = await _sign_in_crm(client, plain, fake_nango, org)
    assert (refused.status_code, refused.json()["detail"]) == (
        422,
        integrations.NO_ACCOUNT,
    )
    agency.down = True
    failed = await _sign_in_crm(client, plain, fake_nango, org, "crm-2")
    assert failed.status_code == 502
    assert fake_nango.deleted == [("crm-1", "highlevel"), ("crm-2", "highlevel")]


async def test_accounts_of_another_workspace_are_hidden(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    async_session: AsyncSession,
) -> None:
    org, _key, plain = org_and_key
    made = (await _sign_in_crm(client, plain, fake_nango, org)).json()
    _org2, _key2, plain2 = await insert_org_and_key(async_session)
    url = f"/integrations/connections/{made['id']}"
    listed = await client.get(f"{url}/accounts", headers=_auth(plain2))
    assert listed.status_code == 404
    picked = await client.patch(
        url, json={"account_id": "loc-1"}, headers=_auth(plain2)
    )
    assert picked.status_code == 404
    agency.down = True
    down = await client.get(f"{url}/accounts", headers=_auth(plain))
    assert down.status_code == 502


@pytest.mark.parametrize("fails", [False, True])
async def test_a_disconnect_uninstalls_the_app_from_that_account(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    fails: bool,
) -> None:
    """Only from the picked account, and a refusal never stops the
    disconnect."""
    org, _key, plain = org_and_key
    made = (await _sign_in_crm(client, plain, fake_nango, org)).json()
    url = f"/integrations/connections/{made['id']}"
    await client.patch(url, json={"account_id": "loc-2"}, headers=_auth(plain))
    if fails:
        agency.uninstall_error = nango.NangoError(500, "no")
    gone = await client.delete(url, headers=_auth(plain))
    assert gone.status_code == 204, gone.text
    assert [u["locationId"] for u in agency.uninstalled] == ([] if fails else ["loc-2"])
    assert all("companyId" not in u for u in agency.uninstalled)
    assert fake_nango.deleted == [("crm-1", "highlevel")]


async def test_the_app_stays_while_another_workspace_uses_the_account(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    async_session: AsyncSession,
) -> None:
    org, _key, plain = org_and_key
    agency.places = {"loc-1": "Harbor Cleaning"}
    first = (await _sign_in_crm(client, plain, fake_nango, org)).json()
    org2, _key2, plain2 = await insert_org_and_key(async_session)
    second = (await _sign_in_crm(client, plain2, fake_nango, org2, "crm-2")).json()
    for made, key, uninstalled in ((first, plain, 0), (second, plain2, 1)):
        gone = await client.delete(
            f"/integrations/connections/{made['id']}", headers=_auth(key)
        )
        assert gone.status_code == 204, gone.text
        assert len(agency.uninstalled) == uninstalled


async def test_a_closed_workspace_uninstalls_before_its_sign_in_goes(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    agency: FakeAgency,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, _key, plain = org_and_key
    agency.places = {"loc-1": "Harbor Cleaning"}
    await _sign_in_crm(client, plain, fake_nango, org)
    seen: list[int] = []

    async def listed(_org):
        return [("crm-1", "highlevel")]

    async def delete(_connection_id, _key):
        seen.append(len(agency.uninstalled))

    monkeypatch.setattr(nango, "list_org_connections", listed)
    monkeypatch.setattr(nango, "delete_connection", delete)
    assert await delete_org_connections(async_session, org) == 1
    assert seen == [1]


async def test_the_crm_login_opens_in_one_window(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _org, _key, plain = org_and_key
    opened = await client.post(
        "/integrations/highlevel/connect-session", headers=_auth(plain)
    )
    assert opened.status_code == 201, opened.text
    assert fake_nango.sign_in_params == {"loginWindowOpenMode": "self"}


@pytest.mark.parametrize("written", [True, False])
async def test_a_crm_save_waits_for_the_sign_ins_details(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch: pytest.MonkeyPatch,
    written: bool,
) -> None:
    """Nango writes the business account after the sign-in window closes. A
    save that comes first waits for it, and never calls it an agency."""
    org, _key, plain = org_and_key
    looks = 0

    async def connection(connection_id, key):
        nonlocal looks
        looks += 1
        config = {"companyId": "co-1", "locationId": "loc-1"}
        return nango.NangoConnection(
            connection_id, key, fake_nango.tags, config if written and looks > 2 else {}
        )

    async def proxy(_method, _path, **_):
        return {"location": {"name": "Northgate Dental"}}

    monkeypatch.setattr(integrations, "DETAILS_SECONDS", 0.2)
    monkeypatch.setattr(integrations, "DETAILS_POLL_SECONDS", 0.01)
    monkeypatch.setattr(nango, "get_connection", connection)
    monkeypatch.setattr(nango, "proxy", proxy)
    fake_nango.tags = {"organization_id": str(org)}
    saved = await client.post(
        "/integrations/highlevel/connections",
        json={"connection_id": "crm-1", "integration_key": "highlevel"},
        headers=_auth(plain),
    )
    assert saved.status_code == (201 if written else 502), saved.text
    assert fake_nango.deleted == ([] if written else [("crm-1", "highlevel")])


async def test_a_calendar_that_does_not_answer_still_connects(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, _key, plain = org_and_key

    async def down(*_a, **_k):
        raise nango.NangoError(502, "bad gateway")

    async def no_subdomain(connection_id, key):
        return nango.NangoConnection(connection_id, key, fake_nango.tags, {})

    monkeypatch.setattr(nango, "proxy", down)
    monkeypatch.setattr(nango, "get_connection", no_subdomain)
    fake_nango.tags = {"organization_id": str(org)}
    made = await client.post(
        "/integrations/outlook_calendar/connections",
        json={"connection_id": "cal-2", "integration_key": "outlook"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    assert made.json()["account"] == ""


async def test_a_calendar_answer_that_is_not_json_still_connects(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The account name is only a label: an answer Hail cannot read leaves it
    empty and the connection is saved, never a failed save with the sign-in
    left in Nango."""
    org, _key, plain = org_and_key

    async def not_json(*_a, **_k):
        raise ValueError("Expecting value: line 1 column 1 (char 0)")

    async def no_subdomain(connection_id, key):
        return nango.NangoConnection(connection_id, key, fake_nango.tags, {})

    monkeypatch.setattr(nango, "proxy", not_json)
    monkeypatch.setattr(nango, "get_connection", no_subdomain)
    fake_nango.tags = {"organization_id": str(org)}
    made = await client.post(
        "/integrations/google_calendar/connections",
        json={"connection_id": "cal-3", "integration_key": "google-calendar"},
        headers=_auth(plain),
    )
    assert made.status_code == 201, made.text
    assert made.json()["account"] == ""


async def test_a_tool_not_set_up_in_nango_is_not_ready_and_never_opens(
    client: httpx.AsyncClient, org_and_key: tuple, fake_nango: FakeNango
) -> None:
    """Until staff add Google Calendar in Nango, the catalog says it is not
    ready and its sign-in window never opens; once added, it is ready."""
    _org, _key, plain = org_and_key
    fake_nango.missing = {"google-calendar"}
    found = await client.get(
        "/integrations/catalog?q=google calendar", headers=_auth(plain)
    )
    assert [(i["id"], i["ready"]) for i in found.json()["items"]] == [
        ("google_calendar", False)
    ]
    zen = await client.get("/integrations/catalog?q=zendesk", headers=_auth(plain))
    assert zen.json()["items"][0]["ready"] is True
    session = await client.post(
        "/integrations/google_calendar/connect-session", headers=_auth(plain)
    )
    assert session.status_code == 503
    assert session.json()["detail"] == NOT_READY

    # Staff add it in Nango; the not-ready answer is held only a short while.
    fake_nango.missing = set()
    nango._ready.clear()
    found = await client.get(
        "/integrations/catalog?q=google calendar", headers=_auth(plain)
    )
    assert found.json()["items"][0]["ready"] is True


async def test_the_ready_check_is_held_between_searches(
    client: httpx.AsyncClient, org_and_key: tuple, fake_nango: FakeNango
) -> None:
    _org, _key, plain = org_and_key
    for _ in range(3):
        await client.get("/integrations/catalog?q=zendesk", headers=_auth(plain))
    assert fake_nango.sessions == [["zendesk", "zendesk-api-key"]]


# ---------------------------------------------------------------------------
# How many tools a plan connects (hailhq.core.plans.CONNECTED_TOOLS). Today's
# catalog has fewer tools than the smallest limit, so these tests lower it.


@pytest.fixture
def billing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")


async def _on_plan(db: AsyncSession, org, tier: str) -> None:
    now = datetime.now(timezone.utc)
    db.add(
        OrganizationPlan(
            organization_id=org,
            tier=tier,
            step_hours=3,
            billing_interval="month",
            status="active",
            stripe_customer_id="cus_test",
            stripe_subscription_id=f"sub_{uuid4().hex}",
            started_at=now,
            current_period_end=now + timedelta(days=30),
        )
    )
    await db.commit()


async def _have(db: AsyncSession, org, *providers: str) -> None:
    for provider in providers:
        db.add(
            IntegrationConnection(
                organization_id=org,
                provider=provider,
                auth_method="oauth",
                nango_integration=provider,
                nango_connection_id=f"have-{provider}",
                account="front@example.com",
            )
        )
    await db.commit()


async def _providers(db: AsyncSession, org) -> set[str]:
    return set(
        (
            await db.execute(
                select(IntegrationConnection.provider).where(
                    IntegrationConnection.organization_id == org
                )
            )
        )
        .scalars()
        .all()
    )


def test_every_tier_with_integrations_has_a_tool_limit() -> None:
    assert set(plans.CONNECTED_TOOLS) == plans.FEATURE_TIERS["integrations"]


async def test_a_new_tool_past_the_plan_limit_is_refused(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
    billing_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the limit no sign-in window opens, and a save that comes anyway
    deletes its new sign-in and adds nothing."""
    monkeypatch.setitem(plans.CONNECTED_TOOLS, "pro", 1)
    org, _key, plain = org_and_key
    await _on_plan(async_session, org, "pro")
    await _have(async_session, org, "google_calendar")
    session = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert session.status_code == 403
    assert "up to 1 connected tools" in session.json()["detail"]
    assert "Billing" in session.json()["detail"]
    assert fake_nango.sessions == []
    saved = await _connect(client, plain, fake_nango, org, "conn-9")
    assert saved.status_code == 403
    assert fake_nango.deleted == [("conn-9", "zendesk")]
    assert await _providers(async_session, org) == {"google_calendar"}


async def test_a_reconnect_at_the_plan_limit_passes(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
    billing_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Renewing the sign-in of a tool already connected is not a new tool."""
    monkeypatch.setitem(plans.CONNECTED_TOOLS, "pro", 1)
    org, _key, plain = org_and_key
    await _on_plan(async_session, org, "pro")
    assert (await _connect(client, plain, fake_nango, org, "conn-1")).status_code == 201
    session = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert session.status_code == 201, session.text
    again = await _connect(client, plain, fake_nango, org, "conn-2")
    assert again.status_code == 201, again.text
    assert fake_nango.deleted == [("conn-1", "zendesk")]


async def test_a_workspace_over_the_limit_keeps_its_tools(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
    billing_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a downgrade below its count, every connection stays listed and
    usable; only a new tool is refused."""
    monkeypatch.setitem(plans.CONNECTED_TOOLS, "pro", 1)
    org, _key, plain = org_and_key
    await _on_plan(async_session, org, "pro")
    await _have(async_session, org, "google_calendar", "outlook_calendar")
    listed = await client.get("/integrations/connections", headers=_auth(plain))
    assert len(listed.json()["items"]) == 2
    for provider in ("google_calendar", "outlook_calendar"):
        assert await usable_connection(async_session, org, provider) is not None
    refused = await client.post(
        "/integrations/zendesk/connect-session", headers=_auth(plain)
    )
    assert refused.status_code == 403


async def test_unlimited_tiers_and_self_host_have_no_tool_limit(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, _key, plain = org_and_key
    await _have(async_session, org, "google_calendar", "outlook_calendar")
    # Billing off (self-host): no plan, no limit.
    assert await plans.connected_tool_limit(async_session, org) is None
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr(settings, "hail_base_url", "https://billing.example")
    for tier in ("business", "enterprise"):
        assert plans.CONNECTED_TOOLS[tier] is None
    await _on_plan(async_session, org, "business")
    assert await plans.connected_tool_limit(async_session, org) is None
    made = await _connect(client, plain, fake_nango, org, "conn-1")
    assert made.status_code == 201, made.text
    assert await _providers(async_session, org) == {
        "google_calendar",
        "outlook_calendar",
        "zendesk",
    }


async def test_a_tool_gone_from_the_catalog_takes_no_place(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    fake_nango: FakeNango,
    async_session: AsyncSession,
    billing_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list hides a connection to a tool the catalog no longer has, so
    the customer cannot disconnect it: it must not count either."""
    monkeypatch.setitem(plans.CONNECTED_TOOLS, "pro", 1)
    monkeypatch.delitem(catalog.INTEGRATIONS, "outlook_calendar")
    org, _key, plain = org_and_key
    await _on_plan(async_session, org, "pro")
    await _have(async_session, org, "outlook_calendar")
    listed = await client.get("/integrations/connections", headers=_auth(plain))
    assert listed.json()["items"] == []
    made = await _connect(client, plain, fake_nango, org, "conn-1")
    assert made.status_code == 201, made.text
