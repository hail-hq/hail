"""End-to-end client tests for the `/email-domains` surface."""

from __future__ import annotations

import json
from uuid import UUID

import httpx
import pytest
import respx
from hail import Client, EmailDomainCreate, EmailDomainPatch
from hail.models import EmailDomainResponse
from pydantic import ValidationError

from tests.conftest import make_dns_check_response, make_email_domain_response

# --------------------------------------------------------------------------- #
# create
# --------------------------------------------------------------------------- #


@respx.mock
async def test_email_domains_create_hail_mail(base_url: str, api_key: str) -> None:
    payload = make_email_domain_response(kind="hail_mail")
    route = respx.post(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(201, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        sd = await c.email_domains.create(
            kind="hail_mail",
            local_prefix_workspace="alice",
            local_prefix_name="acme",
        )
    assert sd.kind == "hail_mail"
    assert sd.domain == "alice+acme@mail.hail.so"

    body = json.loads(route.calls.last.request.content)
    assert body == {
        "kind": "hail_mail",
        "local_prefix_workspace": "alice",
        "local_prefix_name": "acme",
    }


@respx.mock
async def test_email_domains_create_custom_returns_dkim(
    base_url: str, api_key: str
) -> None:
    dkim = [
        {"name": "sel1._domainkey.acme.com", "value": "sel1.dkim.amazonses.com"},
        {"name": "sel2._domainkey.acme.com", "value": "sel2.dkim.amazonses.com"},
        {"name": "sel3._domainkey.acme.com", "value": "sel3.dkim.amazonses.com"},
    ]
    payload = make_email_domain_response(
        kind="custom",
        domain="acme.com",
        verification_status="pending",
        local_prefix_workspace=None,
        local_prefix_name=None,
        dns_records=dkim,
    )
    respx.post(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(201, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        sd = await c.email_domains.create(kind="custom", domain="acme.com")
    assert sd.kind == "custom"
    assert sd.verification_status == "pending"
    assert len(sd.dns_records) == 3
    assert sd.dns_records[0].name == "sel1._domainkey.acme.com"


@respx.mock
async def test_email_domains_create_auto_idempotency_key(
    base_url: str, api_key: str
) -> None:
    route = respx.post(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(201, json=make_email_domain_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.email_domains.create(kind="hail_mail")
    raw = route.calls.last.request.headers["Idempotency-Key"]
    UUID(raw)


# --------------------------------------------------------------------------- #
# get / list
# --------------------------------------------------------------------------- #


@respx.mock
async def test_email_domains_get(base_url: str, api_key: str) -> None:
    payload = make_email_domain_response()
    respx.get(f"{base_url}/email-domains/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        sd = await c.email_domains.get(payload["id"])
    assert str(sd.id) == payload["id"]


@respx.mock
async def test_email_domains_list(base_url: str, api_key: str) -> None:
    items = [
        make_email_domain_response(),
        make_email_domain_response(kind="custom", domain="acme.com"),
    ]
    route = respx.get(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(200, json={"items": items, "next_cursor": None})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        resp = await c.email_domains.list(limit=25)
    assert len(resp.items) == 2
    assert route.calls.last.request.url.params["limit"] == "25"


# --------------------------------------------------------------------------- #
# dns_check
# --------------------------------------------------------------------------- #


@respx.mock
async def test_email_domains_dns_check(base_url: str, api_key: str) -> None:
    domain_id = "11111111-1111-1111-1111-111111111111"
    payload = make_dns_check_response()
    route = respx.get(f"{base_url}/email-domains/{domain_id}/dns-check").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.email_domains.dns_check(domain_id)

    assert route.calls.last.request.method == "GET"
    assert check.zone == "acme.com"
    assert check.dns_provider is not None
    assert check.dns_provider.id == "cloudflare"
    assert check.dns_provider.name == "Cloudflare"
    assert check.dns_provider.dns_url == "https://dash.cloudflare.com"
    assert check.dns_provider.note is None
    assert len(check.records) == 3
    assert check.records[0].name == "sel1._domainkey.acme.com"
    assert check.records[0].observed is True
    assert check.records[1].observed is False
    assert check.records[2].observed is None
    assert check.kind == "custom"
    assert check.dmarc.present is False
    assert check.dmarc.suggested is not None
    assert check.dmarc.suggested.name == "_dmarc.acme.com"
    assert check.dmarc.suggested.value == "v=DMARC1; p=none;"
    assert check.lookup_ok is True


@respx.mock
async def test_email_domains_dns_check_no_provider_hail_mail(
    base_url: str, api_key: str
) -> None:
    """kind='hail_mail' rows do no DNS lookups: provider/zone are null, no records."""
    domain_id = "22222222-2222-2222-2222-222222222222"
    payload = make_dns_check_response(
        dns_provider=None,
        zone=None,
        records=[],
        dmarc_present=True,
        kind="hail_mail",
    )
    respx.get(f"{base_url}/email-domains/{domain_id}/dns-check").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.email_domains.dns_check(domain_id)

    assert check.kind == "hail_mail"
    assert check.dns_provider is None
    assert check.zone is None
    assert check.records == []
    assert check.dmarc.present is True
    assert check.dmarc.suggested is None
    assert check.lookup_ok is True


@respx.mock
async def test_email_domains_dns_check_degraded_shape_on_lookup_failure(
    base_url: str, api_key: str
) -> None:
    """lookup_ok=False means dns_provider/zone/observed/dmarc are unreliable."""
    domain_id = "33333333-3333-3333-3333-333333333333"
    # Built directly, not via make_dns_check_response: that helper always
    # fills in a default DMARC suggestion when dmarc_present is False, but
    # the degraded shape must not suggest a record off unreliable data.
    payload = {
        "kind": "custom",
        "dns_provider": None,
        "zone": None,
        "records": [
            {
                "type": "CNAME",
                "name": "sel1._domainkey.acme.com",
                "value": "sel1.dkim.amazonses.com",
                "priority": None,
                "observed": None,
            },
        ],
        "dmarc": {"present": False, "suggested": None},
        "lookup_ok": False,
    }
    respx.get(f"{base_url}/email-domains/{domain_id}/dns-check").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.email_domains.dns_check(domain_id)

    assert check.lookup_ok is False
    assert check.dns_provider is None
    assert check.zone is None
    assert check.records[0].observed is None
    assert check.dmarc.present is False
    assert check.dmarc.suggested is None


# --------------------------------------------------------------------------- #
# verify / patch / delete
# --------------------------------------------------------------------------- #


@respx.mock
async def test_email_domains_verify(base_url: str, api_key: str) -> None:
    payload = make_email_domain_response(kind="custom", domain="acme.com")
    route = respx.post(f"{base_url}/email-domains/{payload['id']}/verify").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        sd = await c.email_domains.verify(payload["id"])
    assert sd.verification_status == "verified"
    assert route.calls.last.request.method == "POST"


@respx.mock
async def test_email_domains_patch(base_url: str, api_key: str) -> None:
    payload = make_email_domain_response(
        kind="hail_mail",
        domain="bob+acme@mail.hail.so",
        local_prefix_workspace="bob",
        local_prefix_name="acme",
    )
    route = respx.patch(f"{base_url}/email-domains/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        sd = await c.email_domains.patch(payload["id"], local_prefix_workspace="bob")
    assert sd.domain == "bob+acme@mail.hail.so"
    body = json.loads(route.calls.last.request.content)
    assert body == {"local_prefix_workspace": "bob"}


@respx.mock
async def test_email_domains_patch_turns_sending_off(
    base_url: str, api_key: str
) -> None:
    payload = make_email_domain_response(kind="custom", domain="mail.example.com")
    payload["sends_enabled"] = False
    route = respx.patch(f"{base_url}/email-domains/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        dom = await c.email_domains.patch(payload["id"], sends_enabled=False)
    assert json.loads(route.calls.last.request.content) == {"sends_enabled": False}
    assert dom.sends_enabled is False
    assert EmailDomainPatch(sends_enabled=False).sends_enabled is False


@respx.mock
async def test_email_domains_delete(base_url: str, api_key: str) -> None:
    domain_id = "11111111-1111-1111-1111-111111111111"
    route = respx.delete(f"{base_url}/email-domains/{domain_id}").mock(
        return_value=httpx.Response(204)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        result = await c.email_domains.delete(domain_id)
    assert result is None
    assert route.calls.last.request.method == "DELETE"


# --------------------------------------------------------------------------- #
# Model validation
# --------------------------------------------------------------------------- #


def test_email_domain_create_custom_requires_domain() -> None:
    with pytest.raises(ValueError, match="domain is required"):
        EmailDomainCreate(kind="custom")


def test_email_domain_create_hail_mail_rejects_domain() -> None:
    with pytest.raises(ValueError, match="must be omitted"):
        EmailDomainCreate(kind="hail_mail", domain="acme.com")


def test_email_domain_create_custom_rejects_prefixes() -> None:
    with pytest.raises(ValueError, match="only valid"):
        EmailDomainCreate(
            kind="custom", domain="acme.com", local_prefix_workspace="alice"
        )


def test_email_domain_create_invalid_prefix() -> None:
    with pytest.raises(ValueError, match="lowercase"):
        EmailDomainCreate(kind="hail_mail", local_prefix_workspace="Alice!")


def test_email_domain_patch_requires_at_least_one_field() -> None:
    with pytest.raises(ValueError, match="at least one"):
        EmailDomainPatch()


def test_email_domain_models_read_the_deprecated_names() -> None:
    create = EmailDomainCreate(
        kind="hail_mail", local_prefix_user="acme", local_prefix_org="amber"
    )
    assert (create.local_prefix_workspace, create.local_prefix_name) == (
        "acme",
        "amber",
    )
    assert EmailDomainPatch(local_prefix_org="amber").local_prefix_name == "amber"
    with pytest.raises(ValueError, match="deprecated name"):
        EmailDomainPatch(local_prefix_user="acme", local_prefix_workspace="globex")
    # The server folds case and spaces before it compares, so these match.
    same = EmailDomainPatch(local_prefix_user="Acme ", local_prefix_workspace="acme")
    assert same.local_prefix_workspace == "acme"


def test_email_domain_models_keep_the_deprecated_attributes() -> None:
    create = EmailDomainCreate(kind="hail_mail", local_prefix_workspace="acme")
    patch = EmailDomainPatch(local_prefix_name="amber")
    with pytest.warns(DeprecationWarning, match="local_prefix_user"):
        assert create.local_prefix_user == "acme"
    with pytest.warns(DeprecationWarning, match="local_prefix_org"):
        assert patch.local_prefix_org == "amber"
    # Read only: they are not fields.
    assert "local_prefix_user" not in create.model_dump()


def test_email_domain_patch_invalid_prefix() -> None:
    # Validator lowercases before regex-matching, so use a value that
    # still fails after lowercasing (space + '!' aren't in the charset).
    with pytest.raises(ValueError, match="lowercase"):
        EmailDomainPatch(local_prefix_workspace="not valid!")


# --------------------------------------------------------------------------- #
# Inbound fields — webhook_secret survives model_validate
# --------------------------------------------------------------------------- #


@respx.mock
async def test_patch_returns_webhook_secret(base_url: str, api_key: str) -> None:
    """PATCH response containing webhook_secret must not be dropped by the SDK.

    Previously EmailDomainResponse had extra="ignore" semantics (Pydantic's
    default is to ignore unknown fields); adding the field makes the
    once-only secret flow through to the caller.
    """
    domain_id = "22222222-2222-2222-2222-222222222222"
    payload = {
        **make_email_domain_response(domain_id=domain_id),
        "inbound_enabled": True,
        "webhook_url": "https://hooks.example.com/hail",
        "webhook_secret": "whd_abc123",
        "forward_to": None,
        "forward_rate_per_hour": None,
    }
    respx.patch(f"{base_url}/email-domains/{domain_id}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        dom = await c.email_domains.patch(
            domain_id, webhook_url="https://hooks.example.com/hail"
        )
    assert dom.webhook_secret == "whd_abc123"
    assert dom.inbound_enabled is True
    assert dom.webhook_url == "https://hooks.example.com/hail"
    assert dom.forward_to is None
    assert dom.forward_rate_per_hour is None


def test_email_domain_patch_accepts_inbound_fields() -> None:
    p = EmailDomainPatch(
        inbound_enabled=True,
        forward_to=["ops@example.com"],
        webhook_url="https://example.com/hook",
        forward_rate_per_hour=100,
    )
    assert p.inbound_enabled is True


def test_email_domain_patch_still_requires_at_least_one_field() -> None:
    with pytest.raises(ValidationError):
        EmailDomainPatch()


def test_email_domain_response_inbound_fields_default_to_safe_values() -> None:
    """Outbound/existing responses that omit inbound fields must still parse."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from hail.models import EmailDomainResponse

    now = datetime.now(timezone.utc)
    dom = EmailDomainResponse.model_validate(
        {
            "id": str(uuid4()),
            "organization_id": str(uuid4()),
            "kind": "hail_mail",
            "domain": "alice+acme@mail.hail.so",
            "local_prefix_user": "alice",
            "local_prefix_org": "acme",
            "verification_status": "verified",
            "dns_records": [],
            "mail_from_domain": None,
            "mail_from_status": None,
            "provider": "ses",
            "verified_at": now.isoformat(),
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    )
    assert dom.inbound_enabled is False
    assert dom.forward_to is None
    assert dom.webhook_url is None
    assert dom.webhook_secret is None
    assert dom.forward_rate_per_hour is None


@respx.mock
async def test_email_domains_list_exposes_default_from(
    base_url: str, api_key: str
) -> None:
    """The address a send with no ``from_`` uses, before sending anything."""
    respx.get(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [make_email_domain_response(kind="custom", domain="acme.com")],
                "next_cursor": None,
                "default_from": "noreply@acme.com",
            },
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        resp = await c.email_domains.list()
    assert resp.default_from == "noreply@acme.com"


@respx.mock
async def test_email_domains_list_default_from_null_when_ambiguous(
    base_url: str, api_key: str
) -> None:
    respx.get(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    make_email_domain_response(kind="custom", domain="acme.com"),
                    make_email_domain_response(kind="custom", domain="mail.acme.io"),
                ],
                "next_cursor": None,
                "default_from": None,
            },
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        resp = await c.email_domains.list()
    assert resp.default_from is None


async def test_patch_refuses_a_new_agent_with_a_clear() -> None:
    async with Client(api_key="hail_test", base_url="https://api.example") as c:
        with pytest.raises(ValueError, match="not both"):
            await c.email_domains.patch(
                "11111111-1111-1111-1111-111111111111",
                email_agent_id="22222222-2222-2222-2222-222222222222",
                clear_email_agent=True,
            )


def test_email_domain_response_fills_both_prefix_names() -> None:
    """A server from before the rename sends only the old names."""
    old = make_email_domain_response()
    del old["local_prefix_workspace"], old["local_prefix_name"]
    dom = EmailDomainResponse.model_validate(old)
    assert (dom.local_prefix_workspace, dom.local_prefix_name) == ("alice", "acme")

    new = make_email_domain_response()
    del new["local_prefix_user"], new["local_prefix_org"]
    dom = EmailDomainResponse.model_validate(new)
    assert (dom.local_prefix_user, dom.local_prefix_org) == ("alice", "acme")


@respx.mock
async def test_email_domains_deprecated_kwargs_send_the_deprecated_names(
    base_url: str, api_key: str
) -> None:
    payload = make_email_domain_response()
    create = respx.post(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(201, json=payload)
    )
    patch = respx.patch(f"{base_url}/email-domains/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.warns(DeprecationWarning) as caught:
            await c.email_domains.create(
                kind="hail_mail", local_prefix_user="alice", local_prefix_org="acme"
            )
        assert len(caught) == 2
        with pytest.warns(DeprecationWarning):
            await c.email_domains.patch(
                payload["id"], local_prefix_workspace="acme", local_prefix_user="Acme"
            )
        assert json.loads(patch.calls.last.request.content) == {
            "local_prefix_workspace": "acme"
        }
        with pytest.warns(DeprecationWarning, match="local_prefix_org"):
            await c.email_domains.patch(payload["id"], local_prefix_org="amber")
        with pytest.warns(DeprecationWarning), pytest.raises(
            ValueError, match="the two values differ"
        ):
            await c.email_domains.patch(
                payload["id"], local_prefix_workspace="acme", local_prefix_user="bob"
            )
    # An old keyword sends the old key, so a server from before the rename
    # still accepts it.
    assert json.loads(create.calls.last.request.content) == {
        "kind": "hail_mail",
        "local_prefix_user": "alice",
        "local_prefix_org": "acme",
    }
    assert json.loads(patch.calls.last.request.content) == {"local_prefix_org": "amber"}


@respx.mock
async def test_patch_clear_local_prefix_name_sends_null(
    base_url: str, api_key: str
) -> None:
    payload = make_email_domain_response()
    payload.update(
        domain="alice@mail.hail.so", local_prefix_name=None, local_prefix_org=None
    )
    route = respx.patch(
        f"{base_url}/email-domains/11111111-1111-1111-1111-111111111111"
    ).mock(return_value=httpx.Response(200, json=payload))
    async with Client(api_key=api_key, base_url=base_url) as c:
        dom = await c.email_domains.patch(
            "11111111-1111-1111-1111-111111111111", clear_local_prefix_name=True
        )
    assert json.loads(route.calls.last.request.content) == {"local_prefix_name": None}
    assert dom.domain == "alice@mail.hail.so"
    assert dom.local_prefix_name is None
    assert dom.local_prefix_org is None


async def test_patch_refuses_a_name_with_a_clear() -> None:
    async with Client(api_key="hail_test", base_url="https://api.example") as c:
        with pytest.raises(ValueError, match="not both"):
            await c.email_domains.patch(
                "11111111-1111-1111-1111-111111111111",
                local_prefix_name="sales",
                clear_local_prefix_name=True,
            )


@respx.mock
async def test_create_with_an_empty_name_asks_for_a_bare_address(
    base_url: str, api_key: str
) -> None:
    payload = make_email_domain_response()
    payload.update(
        domain="alice@mail.hail.so", local_prefix_name=None, local_prefix_org=None
    )
    route = respx.post(f"{base_url}/email-domains").mock(
        return_value=httpx.Response(201, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        dom = await c.email_domains.create(
            kind="hail_mail", local_prefix_workspace="alice", local_prefix_name=""
        )
    assert json.loads(route.calls.last.request.content) == {
        "kind": "hail_mail",
        "local_prefix_workspace": "alice",
        "local_prefix_name": "",
    }
    assert dom.domain == "alice@mail.hail.so"


def test_request_models_read_an_empty_name_as_none() -> None:
    create = EmailDomainCreate(
        kind="hail_mail", local_prefix_workspace="alice", local_prefix_name=""
    )
    assert create.local_prefix_name is None
    patch = EmailDomainPatch(local_prefix_name="")
    assert patch.local_prefix_name is None
    assert "local_prefix_name" in patch.model_fields_set
    with pytest.raises(ValidationError):
        EmailDomainPatch(local_prefix_workspace="")
