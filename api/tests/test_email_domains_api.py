"""Integration tests for /email-domains routes."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.api.main import app
from hailhq.core.config import settings
from hailhq.core.forward_targets import MAX_PENDING_TARGETS
from hailhq.core.hail_mail import default_workspace_prefix, org_prefix_from_id
from hailhq.core.models import ApiKey, AuditLog, EmailDomain, RetiredHailMailAddress
from hailhq.core.schemas import EmailDomainResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

# --------------------------------------------------------------------------- #
# POST /email-domains
# --------------------------------------------------------------------------- #


async def test_post_custom_domain_returns_dkim_records(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "custom"
    assert body["domain"] == "acme.com"
    assert body["verification_status"] == "pending"
    # 3 from provider (1 DKIM CNAME + MAIL FROM MX + SPF TXT) + 1 receive MX
    assert len(body["dns_records"]) == 4
    email_mock.create_identity.assert_awaited_once_with("acme.com")


async def test_post_custom_returns_dns_records_with_mail_from(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert resp.status_code == 201
    body = resp.json()
    assert "dns_records" in body
    types = {r["type"] for r in body["dns_records"]}
    assert {"CNAME", "MX", "TXT"} <= types
    assert body["mail_from_domain"] == "send.acme.com"
    assert body["mail_from_status"] == "pending"


async def test_post_custom_domain_lowercases_and_validates(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "ACME.COM"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["domain"] == "acme.com"


async def test_post_custom_rejects_invalid_dns_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "not a domain"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_post_custom_requires_domain(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422
    assert "domain is required" in resp.text


async def test_post_hail_mail_uses_explicit_prefixes(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "hail_mail"
    assert body["domain"] == "alice+acme@mail.hail.so"
    assert body["local_prefix_workspace"] == "alice"
    assert body["local_prefix_name"] == "acme"
    assert body["verification_status"] == "verified"
    assert body["dns_records"] == []


async def test_post_hail_mail_user_default_with_derived_org_prefix(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With only HAIL_MAIL_DEFAULT_USER_PREFIX set, the workspace prefix is the env
    default plus a per-org token, and the name prefix is derived from the org id."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "admin")
    org_id, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    expected_org = org_prefix_from_id(org_id)
    assert body["local_prefix_workspace"] == f"admin-{expected_org}"
    assert body["local_prefix_name"] == expected_org
    assert body["domain"] == f"admin-{expected_org}+{expected_org}@mail.hail.so"


async def test_post_hail_mail_uses_hail_mail_from_env(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HAIL_MAIL_FROM is the single-var shortcut for self-host setups."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice+acme@mail.hail.so")
    # User default empty — HAIL_MAIL_FROM should win without it.
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["domain"] == "alice+acme@mail.hail.so"
    assert body["local_prefix_workspace"] == "alice"
    assert body["local_prefix_name"] == "acme"


async def test_post_hail_mail_from_overrides_default_prefix_vars(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HAIL_MAIL_FROM wins over HAIL_MAIL_DEFAULT_USER_PREFIX (highest env precedence)."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice+acme@mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "ignored")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["domain"] == "alice+acme@mail.hail.so"


async def test_post_hail_mail_body_prefixes_override_hail_mail_from(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Body prefixes win over HAIL_MAIL_FROM (highest precedence overall)."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice+acme@mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "bob",
            "local_prefix_name": "beta",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["domain"] == "bob+beta@mail.hail.so"


async def test_post_hail_mail_from_rejects_domain_mismatch(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HAIL_MAIL_FROM's domain must match HAIL_MAIL_BASE_DOMAIN."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice+acme@wrong-domain.com")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503
    assert "HAIL_MAIL_BASE_DOMAIN" in resp.text


async def test_post_hail_mail_from_without_plus_gives_a_bare_address(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A HAIL_MAIL_FROM with no ``+`` pins a bare address: no name prefix."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice@mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["domain"] == "alice@mail.hail.so"
    assert body["local_prefix_name"] is None


async def test_post_hail_mail_from_rejects_an_empty_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``+`` with nothing after it is a typo, not a bare address."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice+@mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503
    assert "<workspace>+<name>" in resp.text


async def test_post_hail_mail_from_rejects_invalid_prefix(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HAIL_MAIL_FROM prefixes must match the local-prefix regex."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    # Uppercase + special chars — invalid even after no lowercasing in env parse.
    monkeypatch.setattr(settings, "hail_mail_from", "Alice!+acme@mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503


async def test_post_hail_mail_503_when_prefix_missing_and_no_default(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    # The name prefix is always derivable now, so only the workspace prefix can be
    # missing — that still yields a 503.
    assert resp.status_code == 503
    assert "local_prefix_workspace" in resp.text


async def test_post_hail_mail_rejects_invalid_prefix(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "Alice!",  # invalid: uppercase + '!'
            "local_prefix_name": "acme",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_post_hail_mail_rejects_domain_in_body(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_post_hail_mail_503_when_base_domain_unset(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503
    assert "HAIL_MAIL_BASE_DOMAIN" in resp.text


async def test_post_custom_rejects_prefix_fields(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={
            "kind": "custom",
            "domain": "acme.com",
            "local_prefix_workspace": "alice",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_patch_hail_mail_updates_prefixes_and_domain(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "u1",
            "local_prefix_name": "o1",
        },
        headers=headers,
    )
    domain_id = created.json()["id"]

    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_workspace": "alice", "local_prefix_name": "acme"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["domain"] == "alice+acme@mail.hail.so"
    assert body["local_prefix_workspace"] == "alice"
    assert body["local_prefix_name"] == "acme"


async def test_patch_hail_mail_partial_update_keeps_other_prefix(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers=headers,
    )
    domain_id = created.json()["id"]

    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_workspace": "bob"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["domain"] == "bob+acme@mail.hail.so"


async def test_patch_on_custom_domain_returns_422(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    resp = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"local_prefix_workspace": "alice"},
        headers=headers,
    )
    assert resp.status_code == 422
    assert "hail_mail" in resp.text


async def test_patch_toggles_sends_enabled_on_custom_domain(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )

    off = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"sends_enabled": False},
        headers=headers,
    )
    assert off.status_code == 200, off.text
    assert off.json()["sends_enabled"] is False

    on = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"sends_enabled": True},
        headers=headers,
    )
    assert on.status_code == 200, on.text
    assert on.json()["sends_enabled"] is True


async def test_patch_sends_enabled_on_hail_mail_returns_422(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hail-mail is the fallback a from-less send resolves to, and system
    mail (forward confirmations) names its address — it always sends."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers=headers,
    )
    resp = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"sends_enabled": False},
        headers=headers,
    )
    assert resp.status_code == 422
    assert "hail-mail address" in resp.text
    assert "sends_enabled" in resp.text


async def test_patch_unknown_returns_404(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.patch(
        "/email-domains/00000000-0000-0000-0000-000000000000",
        json={"local_prefix_workspace": "alice"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 404


async def test_post_duplicate_custom_domain_returns_409(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    r1 = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert r1.status_code == 201
    r2 = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert r2.status_code == 409
    assert "already registered" in r2.text


async def test_post_custom_domain_duplicate_across_orgs_returns_409(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    email_mock: AsyncMock,
) -> None:
    """Custom sender domains are globally unique — a second org attempting to
    register a domain already owned by org A must receive 409, not 201.
    Without the global partial index a second org could ride org A's SES
    verification and intercept their inbound mail."""
    _, _, plain_a = org_and_key
    _, _, plain_b = await insert_org_and_key(async_session)

    r1 = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    assert r1.status_code == 201, r1.text

    r2 = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert r2.status_code == 409, r2.text
    assert "already registered" in r2.text


async def test_post_hail_mail_default_org_prefix_is_per_org_not_shared(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two orgs that both omit prefixes must NOT collide on a shared default.

    Reproduces the multi-tenant bug: the name prefix used to come from a
    deploy-wide constant (HAIL_MAIL_DEFAULT_ORG_PREFIX), so every org
    resolved to the same ``admin+selfhost@…`` address — the first org claimed
    it and every later org hit the global-unique index (409). Both default
    prefixes now carry a per-org token, so the heads differ as well.
    """
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "admin")
    org_a, _, plain_a = org_and_key
    org_b, _, plain_b = await insert_org_and_key(async_session)
    body = {"kind": "hail_mail"}

    r1 = await client.post(
        "/email-domains", json=body, headers={"Authorization": f"Bearer {plain_a}"}
    )
    r2 = await client.post(
        "/email-domains", json=body, headers={"Authorization": f"Bearer {plain_b}"}
    )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text
    d1, d2 = r1.json()["domain"], r2.json()["domain"]
    assert d1 != d2, "two orgs must not share one hail-mail address"
    assert d1.split("+")[0] == default_workspace_prefix("admin", org_a)
    assert d2.split("+")[0] == default_workspace_prefix("admin", org_b)


async def test_post_hail_mail_default_org_prefix_is_deterministic(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-provisioning the same org with no prefixes is idempotent — the
    derived name prefix is a stable function of the organization id, so a
    retry reproduces the same address rather than minting a second one."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "admin")
    _, _, plain = org_and_key
    body = {"kind": "hail_mail"}

    r1 = await client.post(
        "/email-domains", json=body, headers={"Authorization": f"Bearer {plain}"}
    )
    assert r1.status_code == 201, r1.text
    first = r1.json()["domain"]
    r2 = await client.post(
        "/email-domains", json=body, headers={"Authorization": f"Bearer {plain}"}
    )
    # Same org, same derived address → the second POST conflicts with itself
    # (409) rather than producing a different address.
    assert r2.status_code == 409, r2.text
    assert first.startswith("admin-")


async def test_post_hail_mail_duplicate_across_orgs_returns_409(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hail-mail workspace prefix is globally unique — inbound routing matches on
    it with no org scoping, so org B holding org A's prefix would intercept
    org A's mail."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain_a = org_and_key
    _, _, plain_b = await insert_org_and_key(async_session)
    body = {
        "kind": "hail_mail",
        "local_prefix_workspace": "alice",
        "local_prefix_name": "acme",
    }
    r1 = await client.post(
        "/email-domains",
        json=body,
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    assert r1.status_code == 201, r1.text
    r2 = await client.post(
        "/email-domains",
        json=body,
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert r2.status_code == 409, r2.text
    assert r2.json()["detail"] == (
        "hail-mail workspace prefix 'alice' is already taken; "
        "choose a different local_prefix_workspace"
    )


async def test_post_hail_mail_taken_head_with_another_tail_returns_409(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The head alone routes inbound mail, so a different tail does not help."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain_a = org_and_key
    _, _, plain_b = await insert_org_and_key(async_session)

    r1 = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    assert r1.status_code == 201, r1.text
    r2 = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "globex",
        },
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert r2.status_code == 409, r2.text
    assert "'alice' is already taken" in r2.json()["detail"]


async def test_patch_hail_mail_taken_head_returns_409(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain_a = org_and_key
    _, _, plain_b = await insert_org_and_key(async_session)
    for plain, head in ((plain_a, "alice"), (plain_b, "bob")):
        created = await client.post(
            "/email-domains",
            json={
                "kind": "hail_mail",
                "local_prefix_workspace": head,
                "local_prefix_name": "acme",
            },
            headers={"Authorization": f"Bearer {plain}"},
        )
        assert created.status_code == 201, created.text

    resp = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"local_prefix_workspace": "alice"},
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == (
        "hail-mail workspace prefix 'alice' is already taken; "
        "choose a different local_prefix_workspace"
    )


async def test_patch_hail_mail_tail_cannot_claim_a_retired_address(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert created.status_code == 201, created.text
    async_session.add(
        RetiredHailMailAddress(
            local_prefix_workspace="alice",
            local_prefix_name="globex",
            organization_id=uuid.uuid4(),
        )
    )
    await async_session.commit()

    resp = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"local_prefix_name": "globex"},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == (
        "hail-mail address 'alice+globex@mail.hail.so' is already taken; "
        "choose a different local_prefix_name"
    )


async def test_patch_hail_mail_tail_only_keeps_the_head(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert created.status_code == 201, created.text

    resp = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"local_prefix_name": "sales"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["domain"] == "alice+sales@mail.hail.so"


# --------------------------------------------------------------------------- #
# GET /email-domains
# --------------------------------------------------------------------------- #


async def test_list_email_domains_is_org_scoped(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "beta.com"},
        headers=headers,
    )

    resp = await client.get("/email-domains", headers=headers)
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert {r["domain"] for r in items} == {"acme.com", "beta.com"}

    # Foreign org's keys should see none of these.
    _, _, other_plain = await insert_org_and_key(async_session)
    other = await client.get(
        "/email-domains", headers={"Authorization": f"Bearer {other_plain}"}
    )
    assert other.status_code == 200
    assert other.json()["items"] == []


# --------------------------------------------------------------------------- #
# GET /email-domains — default_from
#
# The field answers "what does a send with no `from` go out as?", so every
# case below is paired with the POST /emails behaviour it predicts.
# --------------------------------------------------------------------------- #


async def _verify(client: httpx.AsyncClient, headers: dict, domain: str) -> None:
    created = await client.post(
        "/email-domains", json={"kind": "custom", "domain": domain}, headers=headers
    )
    assert created.status_code == 201
    await client.post(f"/email-domains/{created.json()['id']}/verify", headers=headers)


async def test_default_from_is_the_single_verified_sender(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    await _verify(client, headers, "acme.com")

    resp = await client.get("/email-domains", headers=headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["default_from"] == "noreply@acme.com"


async def test_default_from_is_null_with_several_verified_senders(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    """Null mirrors the 422 a ``from``-less POST /emails now returns."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    await _verify(client, headers, "acme.com")
    await _verify(client, headers, "mail.acme.io")

    resp = await client.get("/email-domains", headers=headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["default_from"] is None


async def test_default_from_shows_the_unminted_hail_mail_address(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no rows at all the address exists nowhere else until a send."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "admin")
    monkeypatch.setattr(settings, "hail_mail_from", "")
    org_id, _, plain = org_and_key

    resp = await client.get(
        "/email-domains", headers={"Authorization": f"Bearer {plain}"}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["items"] == []
    token = org_prefix_from_id(org_id)
    assert body["default_from"] == f"admin-{token}+{token}@mail.hail.so"


async def test_default_from_is_null_when_another_org_retired_the_pinned_head(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
    async_session: AsyncSession,
) -> None:
    """The send would refuse this address, so the preview must not show it."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "team+shared@mail.hail.so")
    org_id, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    async_session.add(
        RetiredHailMailAddress(
            local_prefix_workspace="team",
            local_prefix_name="shared",
            organization_id=uuid.uuid4(),
        )
    )
    await async_session.commit()

    resp = await client.get("/email-domains", headers=headers)

    assert resp.json()["default_from"] is None

    async_session.add(
        RetiredHailMailAddress(
            local_prefix_workspace="team",
            local_prefix_name="old",
            organization_id=org_id,
            retired_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
    )
    await async_session.commit()

    resp = await client.get("/email-domains", headers=headers)

    assert resp.json()["default_from"] == "team+shared@mail.hail.so"


async def test_default_from_is_null_while_a_custom_domain_is_pending(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending row blocks auto-mint, so there is no default to report."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "admin")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "pending.com"},
        headers=headers,
    )
    assert created.status_code == 201  # left unverified

    resp = await client.get("/email-domains", headers=headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["default_from"] is None


async def test_default_from_is_null_when_another_org_owns_the_hail_mail_address(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
    async_session: AsyncSession,
    email_mock: AsyncMock,
) -> None:
    """A pinned HAIL_MAIL_FROM is one address for the whole deployment.

    The first org to send claims it; every other org's mint 409s. Reporting
    the address as ``default_from`` would promise a send the API refuses,
    so the preview must go quiet in exactly the case the send path rejects.
    """
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "team+shared@mail.hail.so")
    _, _, plain_a = org_and_key
    _, _, plain_b = await insert_org_and_key(async_session)

    # Org A sends first and claims team+shared@mail.hail.so.
    claimed = await client.post(
        "/emails",
        json={
            "to": ["alice@example.com"],
            "subject": "hi",
            "body_text": "body",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    assert claimed.status_code == 201, claimed.text
    assert claimed.json()["from_address"] == "team+shared@mail.hail.so"

    headers_b = {"Authorization": f"Bearer {plain_b}"}
    listed = await client.get("/email-domains", headers=headers_b)
    assert listed.status_code == 200, listed.text
    assert listed.json()["default_from"] is None

    # Parity: the send path org B would take really is a refusal.
    sent = await client.post(
        "/emails",
        json={
            "to": ["bob@example.com"],
            "subject": "hi",
            "body_text": "body",
            "recipient_consent": True,
        },
        headers=headers_b,
    )
    assert sent.status_code == 409, sent.text


async def test_default_from_is_null_when_hail_mail_is_unconfigured(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unconfigured deployment must not 503 a plain list read."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "")
    monkeypatch.setattr(settings, "hail_mail_from", "")
    _, _, plain = org_and_key

    resp = await client.get(
        "/email-domains", headers={"Authorization": f"Bearer {plain}"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["default_from"] is None


# --------------------------------------------------------------------------- #
# POST /email-domains/{id}/verify
# --------------------------------------------------------------------------- #


async def test_verify_flips_status_from_pending_to_verified(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.api.routes import email_domains as mod

    monkeypatch.setattr(mod, "resolve_mx", AsyncMock(return_value=[]))
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert created.status_code == 201
    domain_id = created.json()["id"]

    resp = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["verification_status"] == "verified"
    assert body["verified_at"] is not None


async def test_verify_custom_domain_auto_enables_inbound(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.api.routes import email_domains as mod

    monkeypatch.setattr(mod, "resolve_mx", AsyncMock(return_value=[]))
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains", json={"kind": "custom", "domain": "acme.com"}, headers=headers
    )
    domain_id = created.json()["id"]
    # email_mock.get_identity is configured by the test fixture to return a
    # verified ProviderIdentity; mirror the existing verify test's setup.
    resp = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verification_status"] == "verified"
    assert body["inbound_enabled"] is True


async def test_verify_hail_mail_is_a_noop(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
    email_mock: AsyncMock,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers=headers,
    )
    domain_id = created.json()["id"]
    resp = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert resp.status_code == 200
    # Should not have touched SES.
    email_mock.get_identity.assert_not_called()


async def test_verify_returns_404_when_identity_vanished(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    async_session: AsyncSession,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    domain_id = created.json()["id"]
    email_mock.get_identity.side_effect = LookupError("missing")
    resp = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert resp.status_code == 404

    # And the row should be marked failed so subsequent sends fail fast.
    sd = (
        await async_session.execute(
            select(EmailDomain).where(EmailDomain.domain == "acme.com")
        )
    ).scalar_one()
    assert sd.verification_status == "failed"


# --------------------------------------------------------------------------- #
# DELETE /email-domains/{id}
# --------------------------------------------------------------------------- #


async def test_delete_custom_calls_provider_and_deletes_row(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    async_session: AsyncSession,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    domain_id = created.json()["id"]

    resp = await client.delete(f"/email-domains/{domain_id}", headers=headers)
    assert resp.status_code == 204
    email_mock.delete_identity.assert_awaited_once_with("acme.com")
    remaining = (await async_session.execute(select(EmailDomain))).scalars().all()
    assert remaining == []


async def test_delete_hail_mail_does_not_touch_provider(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
    email_mock: AsyncMock,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers=headers,
    )
    domain_id = created.json()["id"]
    resp = await client.delete(f"/email-domains/{domain_id}", headers=headers)
    assert resp.status_code == 204
    email_mock.delete_identity.assert_not_called()


async def test_delete_unknown_returns_404(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.delete(
        "/email-domains/00000000-0000-0000-0000-000000000000",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 404


async def test_delete_with_linked_emails_returns_409_and_skips_provider(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    async_session: AsyncSession,
) -> None:
    """Sender with sent emails returns 409, leaves DB+SES untouched.

    ``emails.email_domain_id`` is ``ON DELETE RESTRICT`` — without the
    pre-check the commit would raise IntegrityError into the caller as a
    500, AND the SES identity would already be gone, leaving a row that
    points at nothing. Verify the pre-check fires first.
    """
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}

    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    domain_id = created.json()["id"]
    await async_session.execute(
        EmailDomain.__table__.update()
        .where(EmailDomain.id == uuid.UUID(domain_id))
        .values(verification_status="verified")
    )
    await async_session.commit()

    sent = await client.post(
        "/emails",
        json={
            "from": "noreply@acme.com",
            "to": ["dest@example.com"],
            "subject": "hi",
            "body_text": "hello",
            "recipient_consent": True,
        },
        headers=headers,
    )
    assert sent.status_code == 201, sent.text

    email_mock.delete_identity.reset_mock()

    resp = await client.delete(f"/email-domains/{domain_id}", headers=headers)
    assert resp.status_code == 409, resp.text
    assert "linked emails" in resp.json()["detail"]
    email_mock.delete_identity.assert_not_called()

    # Row is still there.
    still = (
        await async_session.execute(
            select(EmailDomain).where(EmailDomain.id == uuid.UUID(domain_id))
        )
    ).scalar_one_or_none()
    assert still is not None


async def test_delete_succeeds_even_if_provider_delete_fails(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    async_session: AsyncSession,
) -> None:
    """SES delete failure logs a warning but doesn't fail the request.

    The DB row is the source of truth; an orphaned SES identity is benign
    and operators can prune it manually. Reversed the order so a provider
    blip can't leave the DB pointing at a vanished identity (the old order
    deleted SES first and 502'd, leaking state both ways).
    """
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}

    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    domain_id = created.json()["id"]

    email_mock.delete_identity.side_effect = RuntimeError("ses unavailable")

    resp = await client.delete(f"/email-domains/{domain_id}", headers=headers)
    assert resp.status_code == 204
    email_mock.delete_identity.assert_awaited_once_with("acme.com")

    remaining = (await async_session.execute(select(EmailDomain))).scalars().all()
    assert remaining == []


# --------------------------------------------------------------------------- #
# Audit logging on mutations
# --------------------------------------------------------------------------- #


async def test_email_domain_mutations_write_audit_log(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every mutating handler writes one audit_log row.

    A managed-cloud admin needs to be able to answer "who renamed our
    hail-mail address?" / "who deleted the verified custom domain?" —
    so create, patch, verify, and delete all write a row.
    """
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}

    # create (hail_mail flavor)
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "alice",
            "local_prefix_name": "acme",
        },
        headers=headers,
    )
    assert created.status_code == 201
    domain_id = created.json()["id"]

    # patch
    patch = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_workspace": "bob"},
        headers=headers,
    )
    assert patch.status_code == 200

    # verify (hail_mail is a no-op server-side but still audit-logged)
    verify = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert verify.status_code == 200

    # delete
    delete = await client.delete(f"/email-domains/{domain_id}", headers=headers)
    assert delete.status_code == 204

    actions = (
        (
            await async_session.execute(
                select(AuditLog.action)
                .where(AuditLog.resource_type == "email_domain")
                .order_by(AuditLog.occurred_at.asc())
            )
        )
        .scalars()
        .all()
    )
    # verify hail_mail short-circuits SES but still writes an audit row
    assert actions == [
        "email_domain.create",
        "email_domain.patch",
        "email_domain.verify",
        "email_domain.delete",
    ]


async def test_email_domain_custom_create_writes_audit_log(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
) -> None:
    """Custom-kind create also writes audit log (separate code path from hail_mail)."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}

    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert resp.status_code == 201

    row = (
        await async_session.execute(
            select(AuditLog).where(AuditLog.action == "email_domain.create")
        )
    ).scalar_one()
    assert row.resource_type == "email_domain"
    assert row.payload["kind"] == "custom"
    assert row.payload["domain"] == "acme.com"


@pytest.mark.asyncio
async def test_duplicate_custom_domain_direct_insert_raises_integrity_error(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    async_session: AsyncSession,
) -> None:
    """Custom domains are globally unique at the DB level.  Since 0017,
    directly inserting a second kind='custom' row for the same domain (even
    under a different org_id) must raise IntegrityError.  This is the DB-layer
    proof of the security property: no cross-org SES identity sharing is
    possible for custom domains."""
    from sqlalchemy.exc import IntegrityError as SAIntegrityError

    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert created.status_code == 201, created.text

    # Attempting a direct DB insert for a different org must violate the
    # global partial unique index email_domains_custom_domain_global_uq.
    other_org_id = uuid.uuid4()
    async_session.add(
        EmailDomain(
            organization_id=other_org_id,
            kind="custom",
            domain="acme.com",
            verification_status="pending",
            dns_records=[],
            provider="ses",
        )
    )
    import pytest as _pytest

    with _pytest.raises(
        SAIntegrityError, match="email_domains_custom_domain_global_uq"
    ):
        await async_session.commit()


_ = ApiKey  # re-exposed for type hint in fixtures


# --------------------------------------------------------------------------- #
# GET /email-domains/check-domain
# --------------------------------------------------------------------------- #


async def test_check_domain_free_suggests_apex(
    client: httpx.AsyncClient, org_and_key: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hailhq.api.routes import email_domains as mod

    monkeypatch.setattr(mod, "resolve_mx", AsyncMock(return_value=[]))
    _, _, plain = org_and_key
    resp = await client.get(
        "/email-domains/check-domain",
        params={"domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["in_use"] is False
    assert body["suggested_domain"] == "acme.com"


async def test_check_domain_in_use_suggests_prefix(
    client: httpx.AsyncClient, org_and_key: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hailhq.api.routes import email_domains as mod

    monkeypatch.setattr(
        mod, "resolve_mx", AsyncMock(return_value=["aspmx.l.google.com"])
    )
    _, _, plain = org_and_key
    resp = await client.get(
        "/email-domains/check-domain",
        params={"domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    body = resp.json()
    assert body["in_use"] is True
    assert body["existing_mx"] == ["aspmx.l.google.com"]
    assert body["suggested_domain"] == "inbox.acme.com"


async def test_patch_enables_inbound_without_forward_to(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    email_mock: AsyncMock,
) -> None:
    """Receiving can be turned on webhook-only — no forward_to required."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains", json={"kind": "custom", "domain": "acme.com"}, headers=headers
    )
    domain_id = created.json()["id"]
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"inbound_enabled": True},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["inbound_enabled"] is True


# --------------------------------------------------------------------------- #
# Task 5: receive MX in record list + receive_ready on verify
# --------------------------------------------------------------------------- #


async def test_custom_domain_record_list_includes_receive_mx(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "aws_region", "eu-west-1")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    records = resp.json()["dns_records"]
    mx = [r for r in records if r["type"] == "MX" and r["name"] == "acme.com"]
    assert mx and mx[0]["value"] == "inbound-smtp.eu-west-1.amazonaws.com"
    assert mx[0]["priority"] == 10


async def test_verify_receive_ready_is_true_when_mx_matches(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.api.routes import email_domains as mod

    monkeypatch.setattr(settings, "aws_region", "eu-west-1")
    monkeypatch.setattr(
        mod,
        "resolve_mx",
        AsyncMock(return_value=["inbound-smtp.eu-west-1.amazonaws.com"]),
    )
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    domain_id = created.json()["id"]
    resp = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["receive_ready"] is True


async def test_verify_receive_ready_is_none_when_dns_lookup_raises(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    email_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DNS failure after a successful verify must not 500 — degrades to None.

    The verified status is already committed when resolve_mx is called; a DoH
    timeout or provider outage must not retroactively surface as a 500 to the
    caller.  receive_ready should be None and verification_status 'verified'.
    """
    from hailhq.api.routes import email_domains as mod

    monkeypatch.setattr(
        mod, "resolve_mx", AsyncMock(side_effect=RuntimeError("dns down"))
    )
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    domain_id = created.json()["id"]

    resp = await client.post(f"/email-domains/{domain_id}/verify", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verification_status"] == "verified"
    assert body["receive_ready"] is None


# --------------------------------------------------------------------------- #
# PATCH /email-domains/{id}: agent route
# --------------------------------------------------------------------------- #


async def _hail_mail_and_agent(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    **agent_fields,
) -> tuple[str, str]:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    domain = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "amber-heron",
            "local_prefix_name": "acme",
        },
        headers=headers,
    )
    assert domain.status_code == 201, domain.text
    agent = await client.post(
        "/agents",
        json={"name": "Inbox", "system_prompt": "Help."} | agent_fields,
        headers=headers,
    )
    assert agent.status_code == 201, agent.text
    return domain.json()["id"], agent.json()["id"]


async def test_patch_routes_an_address_to_an_agent(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(client, headers, monkeypatch)

    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id, "email_agent_scope": "anyone"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["email_agent_id"] == agent_id
    assert resp.json()["email_agent_scope"] == "anyone"

    # A field left out keeps its value.
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_scope": "members"},
        headers=headers,
    )
    assert resp.json()["email_agent_id"] == agent_id

    # Null stops replies.
    resp = await client.patch(
        f"/email-domains/{domain_id}", json={"email_agent_id": None}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["email_agent_id"] is None


async def test_a_new_route_starts_at_members(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old "anyone" was chosen for the agent that was cleared."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(client, headers, monkeypatch)
    url = f"/email-domains/{domain_id}"
    await client.patch(
        url,
        json={"email_agent_id": agent_id, "email_agent_scope": "anyone"},
        headers=headers,
    )
    await client.patch(url, json={"email_agent_id": None}, headers=headers)

    resp = await client.patch(url, json={"email_agent_id": agent_id}, headers=headers)
    assert resp.json()["email_agent_scope"] == "members"

    # The same agent keeps what the owner chose.
    await client.patch(url, json={"email_agent_scope": "anyone"}, headers=headers)
    resp = await client.patch(url, json={"email_agent_id": agent_id}, headers=headers)
    assert resp.json()["email_agent_scope"] == "anyone"

    # Another agent does not.
    other = await client.post(
        "/agents", json={"name": "Other", "system_prompt": "Help."}, headers=headers
    )
    resp = await client.patch(
        url, json={"email_agent_id": other.json()["id"]}, headers=headers
    )
    assert resp.json()["email_agent_scope"] == "members"

    # A named scope wins on a new route.
    await client.patch(url, json={"email_agent_id": None}, headers=headers)
    resp = await client.patch(
        url,
        json={"email_agent_id": agent_id, "email_agent_scope": "anyone"},
        headers=headers,
    )
    assert resp.json()["email_agent_scope"] == "anyone"


async def test_a_new_address_defaults_to_members(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, _agent = await _hail_mail_and_agent(client, headers, monkeypatch)
    body = (await client.get(f"/email-domains/{domain_id}", headers=headers)).json()
    assert body["email_agent_id"] is None
    assert body["email_agent_scope"] == "members"


async def test_patch_turns_email_on_for_the_agent_it_routes_to(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent given an address answers it: its Email turns on."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(
        client, headers, monkeypatch, email_enabled=False
    )
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["email_agent_id"] == agent_id
    agent = (await client.get(f"/agents/{agent_id}", headers=headers)).json()
    assert agent["email_enabled"] is True
    # Both trails show the change: the address's and the agent's.
    patch_row = (
        await async_session.execute(
            select(AuditLog).where(AuditLog.action == "email_domain.patch")
        )
    ).scalar_one()
    assert patch_row.payload["agent_email_enabled"] is True
    agent_row = (
        await async_session.execute(
            select(AuditLog).where(AuditLog.action == "agent.update")
        )
    ).scalar_one()
    assert str(agent_row.resource_id) == agent_id
    assert agent_row.resource_type == "agent"
    assert agent_row.payload == {"fields": ["email_enabled"]}


async def test_patch_same_agent_keeps_its_email_off_switch(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-sending the routed agent (to change the scope) keeps Email off."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(client, headers, monkeypatch)
    routed = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert routed.status_code == 200, routed.text
    off = await client.patch(
        f"/agents/{agent_id}", json={"email_enabled": False}, headers=headers
    )
    assert off.status_code == 200, off.text
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id, "email_agent_scope": "members"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    agent = (await client.get(f"/agents/{agent_id}", headers=headers)).json()
    assert agent["email_enabled"] is False


async def test_patch_second_address_keeps_its_email_off_switch(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent that already answers an address keeps Email off on a new one."""
    org_id, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    custom_id, agent_id = await _custom_domain_and_agent(
        client, async_session, headers, org_id, status="verified", inbound=True
    )
    routed = await client.patch(
        f"/email-domains/{custom_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert routed.status_code == 200, routed.text
    off = await client.patch(
        f"/agents/{agent_id}", json={"email_enabled": False}, headers=headers
    )
    assert off.status_code == 200, off.text
    hail_mail_id, _ = await _hail_mail_and_agent(
        client, headers, monkeypatch, name="Desk"
    )
    resp = await client.patch(
        f"/email-domains/{hail_mail_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    agent = (await client.get(f"/agents/{agent_id}", headers=headers)).json()
    assert agent["email_enabled"] is False


async def test_patch_leaves_email_off_when_the_route_is_refused(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(
        client, headers, monkeypatch, email_enabled=False
    )
    paused = await client.patch(
        f"/agents/{agent_id}", json={"status": "paused"}, headers=headers
    )
    assert paused.status_code == 200, paused.text
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == 422
    agent = (await client.get(f"/agents/{agent_id}", headers=headers)).json()
    assert agent["email_enabled"] is False


async def test_patch_leaves_email_off_when_a_later_check_refuses(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal after the route checks (the forward cap) keeps Email off."""
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(
        client, headers, monkeypatch, email_enabled=False
    )
    full = await client.patch(
        f"/email-domains/{domain_id}",
        json={"forward_to": [f"s{i}@example.com" for i in range(MAX_PENDING_TARGETS)]},
        headers=headers,
    )
    assert full.status_code == 200, full.text
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id, "forward_to": ["one-more@example.com"]},
        headers=headers,
    )
    assert resp.status_code == 422, resp.text
    assert "unconfirmed" in resp.text
    agent = (await client.get(f"/agents/{agent_id}", headers=headers)).json()
    assert agent["email_enabled"] is False


async def test_patch_refuses_a_paused_agent(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(
        client, headers, monkeypatch, status="paused"
    )
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == 422
    assert "this agent is paused" in resp.text


async def test_patch_refuses_another_orgs_agent(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, _agent = await _hail_mail_and_agent(client, headers, monkeypatch)
    _, _, other = await insert_org_and_key(async_session)
    theirs = await client.post(
        "/agents",
        json={"name": "Theirs", "system_prompt": "Help."},
        headers={"Authorization": f"Bearer {other}"},
    )
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": theirs.json()["id"]},
        headers=headers,
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "agent not found"


async def test_patch_refuses_an_unknown_scope(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, _agent = await _hail_mail_and_agent(client, headers, monkeypatch)
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_scope": "everyone"},
        headers=headers,
    )
    assert resp.status_code == 422


async def test_deleting_the_agent_clears_the_route(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _hail_mail_and_agent(client, headers, monkeypatch)
    await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    resp = await client.delete(f"/agents/{agent_id}", headers=headers)
    assert resp.status_code == 204, resp.text
    body = (await client.get(f"/email-domains/{domain_id}", headers=headers)).json()
    assert body["email_agent_id"] is None


async def _custom_domain_and_agent(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    headers: dict[str, str],
    org_id: uuid.UUID,
    *,
    status: str,
    inbound: bool,
) -> tuple[str, str]:
    domain = EmailDomain(
        organization_id=org_id,
        kind="custom",
        domain="acme.example",
        verification_status=status,
        provider="ses",
        inbound_enabled=inbound,
        forward_to=["ops@example.com"] if inbound else None,
    )
    async_session.add(domain)
    await async_session.commit()
    agent = await client.post(
        "/agents", json={"name": "Inbox", "system_prompt": "Help."}, headers=headers
    )
    return str(domain.id), agent.json()["id"]


@pytest.mark.parametrize(
    ("status", "inbound", "code", "text"),
    [
        ("verified", True, 200, ""),
        (
            "pending",
            True,
            422,
            "verify this domain before an agent can answer its mail",
        ),
        (
            "verified",
            False,
            422,
            "turn on inbound for this domain before an agent can answer its mail",
        ),
    ],
)
async def test_patch_needs_a_custom_domain_that_receives(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple,
    status: str,
    inbound: bool,
    code: int,
    text: str,
) -> None:
    org_id, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _custom_domain_and_agent(
        client, async_session, headers, org_id, status=status, inbound=inbound
    )
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == code, resp.text
    assert text in resp.text


async def test_patch_needs_a_custom_domain_that_sends(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple,
) -> None:
    org_id, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, agent_id = await _custom_domain_and_agent(
        client, async_session, headers, org_id, status="verified", inbound=True
    )
    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"email_agent_id": agent_id, "sends_enabled": False},
        headers=headers,
    )
    assert resp.status_code == 422, resp.text
    assert "turn on sending for this domain" in resp.text


async def test_clearing_the_route_needs_nothing_from_a_custom_domain(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple,
) -> None:
    org_id, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}"}
    domain_id, _agent = await _custom_domain_and_agent(
        client, async_session, headers, org_id, status="pending", inbound=False
    )
    resp = await client.patch(
        f"/email-domains/{domain_id}", json={"email_agent_id": None}, headers=headers
    )
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------- #
# Deprecated prefix names: local_prefix_user / local_prefix_org
# --------------------------------------------------------------------------- #


def _prefixes(body: dict) -> tuple:
    return (
        body["local_prefix_workspace"],
        body["local_prefix_name"],
        body["local_prefix_user"],
        body["local_prefix_org"],
    )


async def test_post_hail_mail_accepts_the_deprecated_prefix_names(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Released SDK, CLI and MCP versions still send the old names."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_user": "acme",
            "local_prefix_org": "amber",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["domain"] == "acme+amber@mail.hail.so"
    assert _prefixes(body) == ("acme", "amber", "acme", "amber")

    row = await async_session.get(EmailDomain, uuid.UUID(body["id"]))
    assert (row.local_prefix_workspace, row.local_prefix_name) == ("acme", "amber")


async def test_get_returns_both_prefix_names(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "acme",
            "local_prefix_name": "amber",
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    one = await client.get(f"/email-domains/{created.json()['id']}", headers=auth)
    listed = await client.get("/email-domains", headers=auth)
    assert _prefixes(one.json()) == ("acme", "amber", "acme", "amber")
    assert _prefixes(listed.json()["items"][0]) == ("acme", "amber", "acme", "amber")


async def test_patch_accepts_the_deprecated_prefix_names(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "acme",
            "local_prefix_name": "amber",
        },
        headers=auth,
    )
    domain_id = created.json()["id"]

    old = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_user": "acme-labs", "local_prefix_org": "heron"},
        headers=auth,
    )
    assert old.status_code == 200, old.text
    assert old.json()["domain"] == "acme-labs+heron@mail.hail.so"
    assert _prefixes(old.json()) == ("acme-labs", "heron", "acme-labs", "heron")

    # Both names with one value is fine.
    same = await client.patch(
        f"/email-domains/{domain_id}",
        json={
            "local_prefix_name": "amber-heron-42",
            "local_prefix_org": "amber-heron-42",
        },
        headers=auth,
    )
    assert same.status_code == 200, same.text
    assert _prefixes(same.json())[1] == "amber-heron-42"


@pytest.mark.parametrize(
    "body",
    [
        {
            "kind": "hail_mail",
            "local_prefix_workspace": "acme",
            "local_prefix_user": "globex",
        },
        {
            "kind": "hail_mail",
            "local_prefix_name": "amber",
            "local_prefix_org": "heron",
        },
    ],
)
async def test_post_refuses_two_names_with_different_values(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
    body: dict,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains", json=body, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 422, resp.text
    assert "is the deprecated name of" in resp.text


async def test_error_on_an_old_name_points_at_that_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_org": "Not valid!"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert [e["loc"] for e in resp.json()["detail"]] == [["body", "local_prefix_org"]]


async def test_post_refuses_a_reserved_head_under_the_old_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_user": "noreply"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert "workspace prefix 'noreply' is reserved" in resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "local_prefix_user"]


def test_openapi_marks_the_old_prefix_names_deprecated() -> None:
    schemas = app.openapi()["components"]["schemas"]
    for name in ("EmailDomainCreate", "EmailDomainPatch", "EmailDomainResponse"):
        props = schemas[name]["properties"]
        for old in ("local_prefix_user", "local_prefix_org"):
            assert props[old]["deprecated"] is True, (name, old)
        for new in ("local_prefix_workspace", "local_prefix_name"):
            assert "deprecated" not in props[new], (name, new)


async def test_custom_kind_error_names_the_fields_the_caller_sent(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com", "local_prefix_org": "amber"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert "local_prefix_org is only valid when kind='hail_mail'" in resp.text
    assert "local_prefix_name" not in resp.text

    resp = await client.post(
        "/email-domains",
        json={
            "kind": "custom",
            "domain": "acme.com",
            "local_prefix_user": "acme",
            "local_prefix_name": "amber",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert (
        "local_prefix_user/local_prefix_name are only valid when kind='hail_mail'"
        in resp.text
    )


async def test_patch_on_a_custom_row_points_at_the_old_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
) -> None:
    org_id, _, plain = org_and_key
    row = EmailDomain(
        organization_id=org_id,
        kind="custom",
        domain="acme.example.com",
        verification_status="verified",
        provider="ses",
    )
    async_session.add(row)
    await async_session.commit()
    for sent in ("local_prefix_org", "local_prefix_user", "local_prefix_workspace"):
        resp = await client.patch(
            f"/email-domains/{row.id}",
            json={sent: "amber"},
            headers={"Authorization": f"Bearer {plain}"},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"][0]["loc"] == ["body", sent]


async def test_taken_head_under_the_old_name_names_the_old_field(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain_a = org_and_key
    _, _, plain_b = await insert_org_and_key(async_session)
    first = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_user": "acme"},
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    assert first.status_code == 201, first.text

    taken = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_user": "acme"},
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert taken.status_code == 409, taken.text
    assert taken.json()["detail"] == (
        "hail-mail workspace prefix 'acme' is already taken; "
        "choose a different local_prefix_user"
    )

    own = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_workspace": "globex"},
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert own.status_code == 201, own.text
    patched = await client.patch(
        f"/email-domains/{own.json()['id']}",
        json={"local_prefix_user": "acme"},
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert patched.status_code == 409, patched.text
    assert patched.json()["detail"].endswith("choose a different local_prefix_user")


def test_response_reads_a_reply_with_only_the_old_keys() -> None:
    """A stored idempotent reply, or a server before the rename."""
    now = datetime.now(timezone.utc).isoformat()
    parsed = EmailDomainResponse.model_validate(
        {
            "id": str(uuid.uuid4()),
            "organization_id": str(uuid.uuid4()),
            "kind": "hail_mail",
            "domain": "acme+amber@mail.hail.so",
            "local_prefix_user": "acme",
            "local_prefix_org": "amber",
            "verification_status": "verified",
            "dns_records": [],
            "mail_from_domain": None,
            "provider": "ses",
            "verified_at": now,
            "created_at": now,
            "updated_at": now,
        }
    )
    assert (parsed.local_prefix_workspace, parsed.local_prefix_name) == (
        "acme",
        "amber",
    )
    assert parsed.model_dump()["local_prefix_user"] == "acme"


# --------------------------------------------------------------------------- #
# A hail-mail address without a name prefix: <workspace>@<base>
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "name_field",
    [
        {"local_prefix_name": None},
        {"local_prefix_name": ""},
        {"local_prefix_name": "  "},
        {"local_prefix_org": None},
        {"local_prefix_org": ""},
    ],
)
async def test_post_hail_mail_without_a_name_is_the_bare_address(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    name_field: dict,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_workspace": "acme", **name_field},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["domain"] == "acme@mail.hail.so"
    assert _prefixes(body) == ("acme", None, "acme", None)
    row = await async_session.get(EmailDomain, uuid.UUID(body["id"]))
    assert row.local_prefix_name is None


async def test_post_hail_mail_with_the_name_omitted_still_derives_one(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    org_id, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_workspace": "acme"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    token = org_prefix_from_id(org_id)
    assert resp.json()["domain"] == f"acme+{token}@mail.hail.so"


async def test_post_hail_mail_null_name_overrides_hail_mail_from(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "alice+acme@mail.hail.so")
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "hail_mail", "local_prefix_name": None},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["domain"] == "alice@mail.hail.so"


async def test_post_custom_accepts_a_null_name(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    """A custom domain has no name prefix, so "no name" is already true."""
    _, _, plain = org_and_key
    resp = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com", "local_prefix_name": None},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["local_prefix_name"] is None


async def _hail_mail(client: httpx.AsyncClient, auth: dict) -> str:
    created = await client.post(
        "/email-domains",
        json={
            "kind": "hail_mail",
            "local_prefix_workspace": "acme",
            "local_prefix_name": "amber",
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


@pytest.mark.parametrize(
    "clear",
    [
        {"local_prefix_name": None},
        {"local_prefix_name": ""},
        {"local_prefix_org": None},
        {"local_prefix_org": ""},
    ],
)
async def test_patch_clears_the_name_and_sets_it_back(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    clear: dict,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    domain_id = await _hail_mail(client, auth)

    cleared = await client.patch(
        f"/email-domains/{domain_id}", json=clear, headers=auth
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["domain"] == "acme@mail.hail.so"
    assert _prefixes(cleared.json()) == ("acme", None, "acme", None)
    got = await client.get(f"/email-domains/{domain_id}", headers=auth)
    assert got.json()["domain"] == "acme@mail.hail.so"
    assert got.json()["local_prefix_name"] is None

    named = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_name": "sales"},
        headers=auth,
    )
    assert named.status_code == 200, named.text
    assert named.json()["domain"] == "acme+sales@mail.hail.so"
    assert named.json()["local_prefix_name"] == "sales"
    # A name change is not a release: nothing is retired.
    retired = await async_session.execute(select(RetiredHailMailAddress))
    assert retired.scalars().all() == []


async def test_patch_moves_a_bare_address_to_a_new_workspace(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    org_id, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    domain_id = await _hail_mail(client, auth)
    await client.patch(
        f"/email-domains/{domain_id}", json={"local_prefix_name": None}, headers=auth
    )

    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_workspace": "globex"},
        headers=auth,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["domain"] == "globex@mail.hail.so"
    retired = await async_session.execute(
        select(
            RetiredHailMailAddress.local_prefix_workspace,
            RetiredHailMailAddress.local_prefix_name,
            RetiredHailMailAddress.organization_id,
        )
    )
    assert [tuple(r) for r in retired] == [("acme", "", org_id)]


async def test_patch_refuses_a_name_and_a_clear_under_both_names(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    domain_id = await _hail_mail(client, auth)

    resp = await client.patch(
        f"/email-domains/{domain_id}",
        json={"local_prefix_name": "sales", "local_prefix_org": None},
        headers=auth,
    )
    assert resp.status_code == 422
    assert "send only local_prefix_name" in resp.text


async def test_patch_clearing_the_name_on_a_custom_domain_changes_nothing(
    client: httpx.AsyncClient,
    org_and_key: tuple,
) -> None:
    _, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    created = await client.post(
        "/email-domains",
        json={"kind": "custom", "domain": "acme.com"},
        headers=auth,
    )
    resp = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"local_prefix_name": None},
        headers=auth,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["domain"] == "acme.com"

    named = await client.patch(
        f"/email-domains/{created.json()['id']}",
        json={"local_prefix_name": "sales"},
        headers=auth,
    )
    assert named.status_code == 422
    assert "hail_mail" in named.text


async def test_patch_cannot_clear_to_a_bare_address_another_org_gave_up(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    _, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    domain_id = await _hail_mail(client, auth)
    # The retire trigger records a released bare address with an empty name.
    async_session.add(
        RetiredHailMailAddress(
            local_prefix_workspace="acme",
            local_prefix_name="",
            organization_id=uuid.uuid4(),
        )
    )
    await async_session.commit()

    resp = await client.patch(
        f"/email-domains/{domain_id}", json={"local_prefix_name": None}, headers=auth
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == (
        "hail-mail address 'acme@mail.hail.so' is already taken; "
        "choose a different local_prefix_name"
    )


async def test_patch_refuses_a_bare_address_on_a_role_name_head(
    client: httpx.AsyncClient,
    org_and_key: tuple,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older row may keep a role-name head, but only with a name."""
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    org_id, _, plain = org_and_key
    await async_session.execute(
        text(
            "ALTER TABLE email_domains "
            "DISABLE TRIGGER email_domains_guard_hail_mail_head"
        )
    )
    row = EmailDomain(
        organization_id=org_id,
        kind="hail_mail",
        domain="postmaster+acme@mail.hail.so",
        local_prefix_workspace="postmaster",
        local_prefix_name="acme",
        verification_status="verified",
        provider="ses",
    )
    async_session.add(row)
    await async_session.flush()
    await async_session.execute(
        text(
            "ALTER TABLE email_domains "
            "ENABLE TRIGGER email_domains_guard_hail_mail_head"
        )
    )
    await async_session.commit()

    resp = await client.patch(
        f"/email-domains/{row.id}",
        json={"local_prefix_name": None},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 422, resp.text
    assert "bare address is reserved" in resp.text
