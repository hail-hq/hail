"""Routes for managing email-sending domain identities.

POST   /email-domains             — register a custom domain or mint a hail-mail address.
GET    /email-domains             — cursor-paginated list (org-scoped).
GET    /email-domains/{id}        — single domain (org-scoped).
GET    /email-domains/{id}/dns-check — DNS host + record observation + DMARC (org-scoped, read-only).
PATCH  /email-domains/{id}        — edit the workspace/name prefix on a hail-mail row,
                                     or the inbound action (forward_to — new
                                     addresses get a confirm link first).
POST   /email-domains/{id}/verify — re-poll the email provider's view of the identity.
DELETE /email-domains/{id}        — delete from provider + DB (idempotent on missing).

Two flavors of row land here:

* ``kind='custom'`` — caller supplies ``domain``, we call SES
  ``CreateEmailIdentity`` and surface the three DKIM CNAMEs they need to
  publish. The row stays ``verification_status='pending'`` until the
  caller hits the verify endpoint after publishing DNS.
* ``kind='hail_mail'`` — caller may supply ``local_prefix_workspace`` +
  ``local_prefix_name``; otherwise the workspace prefix falls back to
  ``HAIL_MAIL_DEFAULT_USER_PREFIX`` (or ``HAIL_MAIL_FROM``) and the name
  prefix is derived per-org from the organization id, so two orgs can never
  share an address. A null or empty name prefix means no name. The server
  composes ``<workspace>+<name>@<HAIL_MAIL_BASE_DOMAIN>``, or
  ``<workspace>@<HAIL_MAIL_BASE_DOMAIN>`` without a name,
  lands the row ``verified`` immediately (the parent is pre-verified at
  SES out-of-band), and never calls SES. Org admins can later rename
  through ``PATCH``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.route_prefixes import request_mount_prefix
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.dns_lookup import (
    DnsLookupError,
    custom_dns_records,
    detect_dns_provider,
    dmarc_present,
    doh_client,
    observe_record,
    organizational_domain,
    resolve_mx,
    resolve_zone_ns,
    ses_inbound_host,
)
from hailhq.core.email_sender import from_address_for, head_retired_by_other_org
from hailhq.core.forward_targets import (
    MAX_PENDING_TARGETS,
    ConfirmBudgetExceeded,
    IssuedToken,
    PendingLimitExceeded,
    sync_targets,
)
from hailhq.core.hail_mail import (
    ROLE_MAILBOXES,
    default_workspace_prefix,
    org_prefix_from_id,
)
from hailhq.core.models import Agent, Email, EmailDomain, EmailInbox
from hailhq.core.providers.email import EmailProvider, SesEmailProvider
from hailhq.core.schemas import (
    LOCAL_PREFIX,
    RESERVED_WORKSPACE_PREFIXES,
    DmarcCheck,
    DnsProviderSchema,
    DnsRecordSchema,
    DomainCheckResponse,
    EmailDomainCreate,
    EmailDomainDnsCheck,
    EmailDomainListResponse,
    EmailDomainPatch,
    EmailDomainResponse,
    ObservedDnsRecord,
)
from hailhq.core.system_email import (
    SYSTEM_KIND_FORWARD_CONFIRM,
    confirm_url,
    enqueue_system_email,
    noreply_address,
    render_forward_confirm,
    sending_identity,
)
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/email-domains",
    tags=["email-domains"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

_DEFAULT_LIST_LIMIT = 50
_MAX_LIST_LIMIT = 200

# GET /{id}/dns-check: worst-case sequential cost is the zone walk (one 5s
# DoH call per label down to the organizational domain) plus the DMARC
# lookups, so bound the whole
# lookup section under the console's 10s poll interval for a pending
# domain — a timeout degrades to lookup_ok=False, never a 5xx or a hang.
_DNS_CHECK_DEADLINE_S = 8.0


# --------------------------------------------------------------------------- #
# Email-provider dependency (overridable in tests).
# --------------------------------------------------------------------------- #


_email_provider_singleton: EmailProvider | None = None


async def get_email_provider() -> EmailProvider:
    """Process-wide ``EmailProvider`` built lazily on first use.

    Lazy so the AWS SDK isn't imported / a SESv2 client isn't built until
    a route needs it — keeps import-time settings out of the hot path and
    lets the rest of the API boot with no AWS creds at all.
    """
    global _email_provider_singleton
    if _email_provider_singleton is None:
        _email_provider_singleton = SesEmailProvider()
    return _email_provider_singleton


def _parse_hail_mail_from(addr: str) -> tuple[str, str | None]:
    """Split ``HAIL_MAIL_FROM`` into ``(workspace_prefix, name_prefix)``.

    ``<workspace>@<base>`` (no ``+``) gives no name prefix: a bare address.

    Raises HTTPException 503 with a specific message on malformed input
    — wrong shape, prefix charset violations, or domain mismatch against
    ``HAIL_MAIL_BASE_DOMAIN``. The misconfiguration belongs to the
    operator's ``.env``, so 503 (service-unavailable) is the right shape:
    the API is up but the configured From-address is broken.
    """
    local, _, domain = addr.partition("@")
    if not local or not domain:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"HAIL_MAIL_FROM={addr!r} is not a valid email "
                "(expected <workspace>[+<name>]@<HAIL_MAIL_BASE_DOMAIN>)"
            ),
        )
    base = settings.hail_mail_base_domain
    if base and domain != base:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"HAIL_MAIL_FROM domain {domain!r} must match "
                f"HAIL_MAIL_BASE_DOMAIN ({base!r})"
            ),
        )
    workspace, sep, name = local.partition("+")
    if not workspace or (sep and not name):
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"HAIL_MAIL_FROM local-part {local!r} must be "
                "<workspace> or <workspace>+<name> (e.g. hi or hi+selfhost)"
            ),
        )
    if not LOCAL_PREFIX.match(workspace) or (sep and not LOCAL_PREFIX.match(name)):
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"HAIL_MAIL_FROM prefixes ({workspace!r}, {name!r}) must each "
                "match ^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$"
            ),
        )
    return workspace, name or None


def resolve_hail_mail_prefixes(
    body_workspace: str | None,
    body_name: str | None,
    organization_id: UUID,
    *,
    name_sent: bool = False,
) -> tuple[str, str | None]:
    """Pick the workspace/name prefixes for a hail-mail address.

    Workspace-prefix precedence (highest wins):

    1. Explicit ``body_workspace`` (the POST body's ``local_prefix_workspace``).
    2. ``HAIL_MAIL_FROM`` env var (single-shot ``<workspace>+<name>@<base>``).
    3. ``HAIL_MAIL_DEFAULT_USER_PREFIX`` env var, plus a per-org token: one
       row per deployment may hold a workspace prefix, so a shared value
       would 409 every org after the first.

    Name-prefix precedence:

    1. Explicit ``body_name``. With ``name_sent`` a ``None`` here is the
       caller's choice: no name, a bare ``<workspace>@<base>``.
    2. ``HAIL_MAIL_FROM`` name part — the single-tenant self-host opt-in.
       A bare ``HAIL_MAIL_FROM`` gives no name.
    3. ``org_prefix_from_id(organization_id)`` — derived per-org so a
       multi-tenant deployment never mints one shared address. (This
       replaced ``HAIL_MAIL_DEFAULT_ORG_PREFIX``, a deploy-wide constant
       that every org collided on: the first org claimed it and the global
       unique index 409'd the rest.)

    Returns ``(workspace_prefix, name_prefix)``; ``name_prefix`` is ``None``
    for a bare address. Raises HTTPException 503 only if the workspace prefix
    has no source — the name prefix is always derivable.
    """
    env_workspace: str = ""
    env_name: str | None = None
    if settings.hail_mail_from:
        env_workspace, env_name = _parse_hail_mail_from(settings.hail_mail_from)

    default = settings.hail_mail_default_user_prefix
    workspace = (
        body_workspace
        or env_workspace
        or (default and default_workspace_prefix(default, organization_id))
    )
    if name_sent or body_name is not None:
        name = body_name
    elif settings.hail_mail_from:
        name = env_name
    else:
        name = org_prefix_from_id(organization_id)
    if workspace in RESERVED_WORKSPACE_PREFIXES:
        raise unprocessable(
            f"workspace prefix {workspace!r} is reserved",
            loc=["body", "local_prefix_workspace"],
        )
    if not workspace:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "hail-mail prefixes are not configured: missing "
                "local_prefix_workspace (or HAIL_MAIL_FROM / "
                "HAIL_MAIL_DEFAULT_USER_PREFIX)"
            ),
        )
    return workspace, name


def _refuse_bare_role_address(
    workspace_prefix: str, name_prefix: str | None, field: str
) -> None:
    """422 for a bare address on a role-name head (``postmaster@<base>``).

    New heads may not be role names at all (create refuses them as reserved
    workspace prefixes). An older row may keep one, but only with a name: the
    bare role address belongs to the operator of the base domain. The
    database guard refuses it too.
    """
    if name_prefix is None and workspace_prefix in ROLE_MAILBOXES:
        raise unprocessable(
            f"hail-mail address {workspace_prefix!r} needs a name prefix: "
            "the bare address is reserved",
            loc=["body", field],
        )


HAIL_MAIL_EXISTS_DETAIL = (
    "this organization already has a hail-mail address; "
    "change it with PATCH /email-domains/{id}"
)


def taken_workspace_prefix_detail(
    workspace_prefix: str, field: str = "local_prefix_workspace"
) -> str:
    """409 text for a workspace prefix another hail-mail row already holds.

    ``field`` is the name the caller sent: the new one or its deprecated name.
    """
    return (
        f"hail-mail workspace prefix {workspace_prefix!r} is already taken; "
        f"choose a different {field}"
    )


def compose_hail_mail_address(workspace_prefix: str, name_prefix: str | None) -> str:
    """``<workspace>+<name>@<HAIL_MAIL_BASE_DOMAIN>``; fails fast if base is unset.

    No name prefix gives the bare ``<workspace>@<HAIL_MAIL_BASE_DOMAIN>``.
    """
    base = settings.hail_mail_base_domain
    if not base:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "hail-mail is not configured on this server; set "
                "HAIL_MAIL_BASE_DOMAIN to enable, or register a custom domain "
                "with kind='custom'"
            ),
        )
    local = f"{workspace_prefix}+{name_prefix}" if name_prefix else workspace_prefix
    return f"{local}@{base}"


# --------------------------------------------------------------------------- #
# Agent routes: shared by the domain's agent and its email inboxes' agents.
# --------------------------------------------------------------------------- #


def new_hail_mail_row(organization_id: UUID) -> EmailDomain:
    """A workspace's hail-mail address as a new row, not yet added: its
    prefixes come from the organization id. 503 when the deployment has no
    base domain or workspace prefix for it."""
    workspace_prefix, name_prefix = resolve_hail_mail_prefixes(
        None, None, organization_id
    )
    address = compose_hail_mail_address(workspace_prefix, name_prefix)
    sd = EmailDomain(
        organization_id=organization_id,
        kind="hail_mail",
        domain=address,
        local_prefix_workspace=workspace_prefix,
        local_prefix_name=name_prefix,
        verification_status="verified",
        dns_records=[],
        mail_from_domain=None,
        provider="ses",
        verified_at=datetime.now(timezone.utc),
    )
    return sd


def refuse_unready_domain(
    sd: EmailDomain, *, field: str, inbound_enabled: bool, sends_enabled: bool
) -> None:
    """422 naming ``field`` when no agent may answer mail to ``sd`` yet: a
    custom domain must be verified, with inbound and sending on."""
    # A hail-mail address always receives: the route is its own switch.
    if sd.kind == "custom" and sd.verification_status != "verified":
        raise unprocessable(
            "verify this domain before an agent can answer its mail",
            loc=["body", field],
        )
    if sd.kind == "custom" and not inbound_enabled:
        raise unprocessable(
            "turn on inbound for this domain before an agent can answer its mail",
            loc=["body", field],
        )
    if sd.kind == "custom" and not sends_enabled:
        raise unprocessable(
            "turn on sending for this domain before an agent can answer its mail",
            loc=["body", field],
        )


async def email_route_agent(
    db: AsyncSession,
    organization_id: UUID,
    sd: EmailDomain,
    agent_id: UUID,
    *,
    field: str,
    inbound_enabled: bool,
    sends_enabled: bool,
) -> Agent:
    """The agent ``agent_id`` when it may answer mail to ``sd``: in the
    organization (404 otherwise) and live. A custom domain must be verified,
    with inbound and sending on (``inbound_enabled``/``sends_enabled`` as they
    will be after this request). 422 names ``field``."""
    agent = (
        await db.execute(
            select(Agent).where(
                Agent.id == agent_id, Agent.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="agent not found"
        )
    if agent.status != "live":
        raise unprocessable("this agent is paused", loc=["body", field])
    refuse_unready_domain(
        sd, field=field, inbound_enabled=inbound_enabled, sends_enabled=sends_enabled
    )
    return agent


async def turn_email_on(db: AsyncSession, agent: Agent) -> bool:
    """Giving an agent its first address (a domain or an email inbox) turns
    its Email on: an agent that has an address but does not answer email would
    leave that mail unanswered. Call after every refusal, so a refused route
    changes nothing. An agent that already answers another address with Email
    off was switched off by its owner, and that switch stays. True when it
    turned Email on."""
    if agent.email_enabled:
        return False
    for model in (EmailDomain, EmailInbox):
        found = await db.execute(
            select(model.id).where(model.email_agent_id == agent.id).limit(1)
        )
        if found.first() is not None:
            return False
    agent.email_enabled = True
    agent.updated_at = datetime.now(timezone.utc)
    return True


# --------------------------------------------------------------------------- #
# Sender selection — shared by POST /emails and GET /email-domains.
# --------------------------------------------------------------------------- #


async def verified_senders(
    db: AsyncSession, organization_id: UUID
) -> list[EmailDomain]:
    """The verified identities a ``from``-less send picks from, oldest first.

    A verified custom domain wins: every org holds a hail-mail address by
    default, so an org that verified its own domain means to send from it.
    The hail-mail address is a candidate only with no verified custom domain,
    and stays available through an explicit ``from``. Ordered by ``created_at``
    so a single-identity org resolves the same row on every retry.

    A row the org switched off (``sends_enabled = false``) is never a
    candidate. Dropping it here shapes every downstream case: a ``from``-less
    send falls back to the hail-mail address, and a pending custom row that
    is switched off no longer causes the "pending DKIM" 422 — the org said
    it must not send, so it must not block sending either.
    """
    stmt = (
        select(EmailDomain)
        .where(EmailDomain.organization_id == organization_id)
        .where(EmailDomain.verification_status == "verified")
        .where(EmailDomain.sends_enabled)
        .order_by(EmailDomain.created_at.asc())
    )
    verified = list((await db.execute(stmt)).scalars().all())
    return [sd for sd in verified if sd.kind == "custom"] or verified


async def first_pending_custom(db: AsyncSession, organization_id: UUID) -> str | None:
    """The domain of one custom row still waiting on DKIM, if any.

    Switched-off rows (``sends_enabled = false``) are excluded: they must
    not send and must not block a from-less send either.
    """
    stmt = (
        select(EmailDomain.domain)
        .where(EmailDomain.organization_id == organization_id)
        .where(EmailDomain.kind == "custom")
        .where(EmailDomain.verification_status == "pending")
        .where(EmailDomain.sends_enabled)
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def preview_default_from(db: AsyncSession, organization_id: UUID) -> str | None:
    """The address a ``from``-less send would use right now, or ``None``.

    ``None`` means "a ``from``-less send will not go out": the org owns
    several verified custom domains and must name one (``resolve_sender``
    raises 422), it owns none that can send yet, or the hail-mail address
    it would mint belongs to another tenant (409). Mirrors
    ``resolve_sender`` case for case — the two must not drift, which is
    why both read ``verified_senders`` / ``first_pending_custom``.

    Never raises: hail-mail being unconfigured is a normal deployment
    posture and must not break ``GET /email-domains``.
    """
    verified = await verified_senders(db, organization_id)
    if len(verified) != 1:
        return None if verified else await _unminted_hail_mail(db, organization_id)
    return from_address_for(verified[0])


async def _unminted_hail_mail(db: AsyncSession, organization_id: UUID) -> str | None:
    """The hail-mail address a first send would mint, if it would mint one."""
    if await first_pending_custom(db, organization_id) is not None:
        # resolve_sender 422s on this state instead of minting.
        return None
    try:
        workspace_prefix, name_prefix = resolve_hail_mail_prefixes(
            None, None, organization_id
        )
        address = compose_hail_mail_address(workspace_prefix, name_prefix)
    except HTTPException:
        # 503 from either helper — the operator has not configured
        # hail-mail. Not an error for a read; there simply is no default.
        return None

    # The hail-mail workspace prefix is unique across the whole deployment, not
    # per org. ``HAIL_MAIL_FROM`` pins one for every tenant, so on a
    # multi-tenant deployment the first org to send claims it and the mint
    # 409s for everyone else (emails.py, the IntegrityError branch). Report
    # no default rather than an address the send would refuse.
    owner = (
        await db.execute(
            select(EmailDomain.organization_id).where(
                EmailDomain.kind == "hail_mail",
                EmailDomain.local_prefix_workspace == workspace_prefix,
            )
        )
    ).scalar_one_or_none()
    if owner is not None and owner != organization_id:
        return None
    if await head_retired_by_other_org(db, workspace_prefix, organization_id):
        return None
    return address


# --------------------------------------------------------------------------- #
# POST /email-domains
# --------------------------------------------------------------------------- #


@router.post(
    "",
    response_model=EmailDomainResponse,
    status_code=http_status.HTTP_201_CREATED,
)
async def create_email_domain(
    body: EmailDomainCreate,
    response: Response,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    email_provider: Annotated[EmailProvider, Depends(get_email_provider)],
) -> EmailDomainResponse:
    """Register a sender identity to send outbound email through.

    kind="hail_mail" mints an address on the shared hail-mail domain and is
    immediately verified — no DNS work needed. kind="custom" registers your
    own domain with SES and returns DKIM records; the domain stays
    unverified (POST /v1/email-domains/{domain_id}/verify) until you publish
    those DNS records and Hail confirms them.
    """
    if body.kind == "hail_mail":
        workspace_prefix, name_prefix = resolve_hail_mail_prefixes(
            body.local_prefix_workspace,
            body.local_prefix_name,
            principal.organization_id,
            name_sent=body.name_prefix_sent,
        )
        address = compose_hail_mail_address(workspace_prefix, name_prefix)
        sd = EmailDomain(
            organization_id=principal.organization_id,
            kind="hail_mail",
            domain=address,
            local_prefix_workspace=workspace_prefix,
            local_prefix_name=name_prefix,
            # Parent domain is pre-verified by the operator out-of-band.
            verification_status="verified",
            dns_records=[],
            mail_from_domain=None,
            provider="ses",
            # Shared parent identity — DELETE skips SES for hail_mail rows so
            # the parent is never passed to ses:DeleteEmailIdentity.
            provider_resource_id=settings.hail_mail_base_domain or None,
            verified_at=datetime.now(timezone.utc),
        )
        db.add(sd)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            existing = await db.execute(
                select(EmailDomain.id).where(
                    EmailDomain.organization_id == principal.organization_id,
                    EmailDomain.kind == "hail_mail",
                )
            )
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    HAIL_MAIL_EXISTS_DETAIL
                    if existing.first() is not None
                    else taken_workspace_prefix_detail(
                        workspace_prefix,
                        body.prefix_field("local_prefix_workspace"),
                    )
                ),
            ) from exc
        await db.refresh(sd)
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="email_domain.create",
            resource_type="email_domain",
            resource_id=sd.id,
            payload={"kind": "hail_mail", "domain": sd.domain},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
        response.headers["Location"] = (
            f"{request_mount_prefix(request)}/email-domains/{sd.id}"
        )
        return EmailDomainResponse.model_validate(sd)

    # kind == 'custom' — call SES, persist DKIM records, ask the tenant to
    # publish DNS. The row stays pending until POST /verify flips it.
    assert body.domain is not None  # validator enforced
    domain = body.domain

    try:
        identity = await email_provider.create_identity(domain)
    except Exception as exc:
        logger.warning(
            "ses create_identity failed for org=%s domain=%s",
            principal.organization_id,
            domain,
            exc_info=True,
        )
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY,
            detail="email provider rejected the domain; check provider logs",
        ) from exc

    sd = EmailDomain(
        organization_id=principal.organization_id,
        kind="custom",
        domain=domain,
        verification_status=identity.verification_status,
        dns_records=custom_dns_records(domain, identity.dkim_records),
        mail_from_domain=identity.mail_from_domain,
        mail_from_status=identity.mail_from_status,
        provider="ses",
        provider_resource_id=identity.provider_resource_id,
    )
    db.add(sd)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"sender domain {domain!r} is already registered",
        ) from exc
    await db.refresh(sd)
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="email_domain.create",
        resource_type="email_domain",
        resource_id=sd.id,
        payload={"kind": "custom", "domain": sd.domain},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    response.headers["Location"] = (
        f"{request_mount_prefix(request)}/email-domains/{sd.id}"
    )
    return EmailDomainResponse.model_validate(sd)


# --------------------------------------------------------------------------- #
# GET /email-domains
# --------------------------------------------------------------------------- #


@router.get(
    "",
    response_model=EmailDomainListResponse,
)
async def list_email_domains(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
) -> EmailDomainListResponse:
    """List sender domains/identities for the caller's organization.

    Cursor-paginated, newest first. The response also includes
    default_from — the address a from-less POST /v1/emails would use right
    now given the org's current verified senders.
    """
    stmt = select(EmailDomain).where(
        EmailDomain.organization_id == principal.organization_id
    )
    rows, next_cursor = await fetch_cursor_page(
        db,
        stmt,
        EmailDomain.created_at,
        EmailDomain.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )

    return EmailDomainListResponse(
        items=[EmailDomainResponse.model_validate(r) for r in rows],
        next_cursor=next_cursor,
        # Whole-org answer, not a property of this page: computed from
        # every verified row, so it stays correct while paging.
        default_from=await preview_default_from(db, principal.organization_id),
    )


# --------------------------------------------------------------------------- #
# GET /email-domains/check-domain
# --------------------------------------------------------------------------- #


@router.get(
    "/check-domain",
    response_model=DomainCheckResponse,
)
async def check_domain(
    domain: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> DomainCheckResponse:
    """Does this domain already receive mail? Drives apex-vs-prefix onboarding."""
    apex = domain.strip().lower().lstrip(".")
    mx = await resolve_mx(apex)
    in_use = len(mx) > 0
    return DomainCheckResponse(
        domain=apex,
        in_use=in_use,
        existing_mx=mx,
        suggested_domain=f"inbox.{apex}" if in_use else apex,
    )


# --------------------------------------------------------------------------- #
# GET /email-domains/{id}
# --------------------------------------------------------------------------- #


@router.get(
    "/{domain_id}",
    response_model=EmailDomainResponse,
)
async def get_email_domain(
    domain_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailDomainResponse:
    """Fetch one sender domain/identity by id, including its DNS records.

    Org-scoped: returns 404 for a domain belonging to a different
    organization. For a pending custom domain, dns_records lists the DKIM
    records still to publish.
    """
    stmt = select(EmailDomain).where(
        EmailDomain.id == domain_id,
        EmailDomain.organization_id == principal.organization_id,
    )
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="sender domain not found",
        )
    return EmailDomainResponse.model_validate(sd)


# --------------------------------------------------------------------------- #
# GET /email-domains/{id}/dns-check
# --------------------------------------------------------------------------- #


@router.get(
    "/{domain_id}/dns-check",
    response_model=EmailDomainDnsCheck,
)
async def dns_check_email_domain(
    domain_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailDomainDnsCheck:
    """Guided DNS check: detect the tenant's DNS host and confirm published records.

    Read-only — runs live lookups against public DNS (no resolver
    dependency) and never touches verification_status; SES stays the
    authority for that (see POST /{domain_id}/verify). Org-scoped: returns
    404 for a domain belonging to a different organization. kind='hail_mail'
    rows do no DNS lookups at all — the shared hail-mail domain has nothing
    for the tenant to publish.
    """
    stmt = select(EmailDomain).where(
        EmailDomain.id == domain_id,
        EmailDomain.organization_id == principal.organization_id,
    )
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="sender domain not found",
        )

    if sd.kind == "hail_mail":
        return EmailDomainDnsCheck(
            kind=sd.kind,
            dns_provider=None,
            zone=None,
            records=[],
            dmarc=DmarcCheck(present=False, suggested=None),
            lookup_ok=True,
        )

    async def _observe_or_none(
        record: dict[str, Any], client: httpx.AsyncClient
    ) -> bool | None:
        # One record's failed lookup (e.g. a DKIM label that keeps
        # answering SERVFAIL) must not hide every other record's result:
        # it reports observed=None, "could not check", on its own.
        try:
            return await observe_record(record, client=client)
        except DnsLookupError:
            return None

    zone = ""
    nameservers: list[str] = []
    observed_flags: list[bool | None] = [None] * len(sd.dns_records)
    dmarc_ok = False
    lookup_ok = True
    try:
        # One client for the whole check, so its ~8 lookups share a TLS
        # connection to the DoH host.
        async with asyncio.timeout(_DNS_CHECK_DEADLINE_S), doh_client() as client:
            # Zone resolution and per-record observation are independent
            # of each other, so they run concurrently. A TaskGroup (not
            # gather) so a failed zone walk cancels the record lookups
            # still in flight instead of leaving them to run out their
            # own timeouts after the response has gone.
            async with asyncio.TaskGroup() as tg:
                zone_task = tg.create_task(resolve_zone_ns(sd.domain, client=client))
                observe_tasks = [
                    tg.create_task(_observe_or_none(record, client))
                    for record in sd.dns_records
                ]
            zone, nameservers = zone_task.result()
            observed_flags = [t.result() for t in observe_tasks]

            # DMARC needs the resolved zone, so it can only be looked up
            # afterwards (and only when a zone was found). RFC 7489
            # §6.6.3: a receiver checks _dmarc.<sending domain>, then
            # _dmarc.<organizational domain> — not the zone apex, which
            # for a delegated subzone (mail.acme.com) would miss the
            # parent's policy at _dmarc.acme.com. An apex domain is its
            # own organizational domain, so the set keeps that case to
            # one lookup.
            if zone:
                dmarc_names = {sd.domain.lower(), organizational_domain(sd.domain)}
                async with asyncio.TaskGroup() as tg:
                    dmarc_tasks = [
                        tg.create_task(dmarc_present(name, client=client))
                        for name in sorted(dmarc_names)
                    ]
                dmarc_ok = any(t.result() for t in dmarc_tasks)
    except* (DnsLookupError, TimeoutError):
        # The zone or DMARC lookup failed, or the whole section blew the
        # deadline. Nothing looked up so far is reliable enough to tell the
        # customer their records are missing — degrade instead of guessing
        # or 5xx-ing. (No `return` here: it is a SyntaxError in `except*`.)
        lookup_ok = False

    if not lookup_ok:
        return EmailDomainDnsCheck(
            kind=sd.kind,
            dns_provider=None,
            zone=None,
            records=[
                ObservedDnsRecord(**record, observed=None) for record in sd.dns_records
            ],
            dmarc=DmarcCheck(present=False, suggested=None),
            lookup_ok=False,
        )

    records = [
        ObservedDnsRecord(**record, observed=observed)
        for record, observed in zip(sd.dns_records, observed_flags)
    ]
    if not zone:
        # No zone → nowhere to point a provider link or a DMARC record at.
        # Every lookup that ran, ran to completion, so this is a genuine
        # "not found", not a failure.
        return EmailDomainDnsCheck(
            kind=sd.kind,
            dns_provider=None,
            zone=None,
            records=records,
            dmarc=DmarcCheck(present=False, suggested=None),
            lookup_ok=True,
        )

    provider = detect_dns_provider(nameservers)
    # The suggestion is named for the zone apex: that is the zone the
    # customer edits, and it is only made when neither name a receiver
    # checks has a policy.
    suggested = (
        None
        if dmarc_ok
        else DnsRecordSchema(
            type="TXT",
            name=f"_dmarc.{zone}",
            value="v=DMARC1; p=none;",
            priority=None,
        )
    )
    return EmailDomainDnsCheck(
        kind=sd.kind,
        dns_provider=(
            DnsProviderSchema(
                id=provider.id,
                name=provider.name,
                dns_url=provider.dns_url,
                note=provider.note,
            )
            if provider is not None
            else None
        ),
        zone=zone,
        records=records,
        dmarc=DmarcCheck(present=dmarc_ok, suggested=suggested),
        lookup_ok=True,
    )


# --------------------------------------------------------------------------- #
# PATCH /email-domains/{id}
# --------------------------------------------------------------------------- #


@router.patch(
    "/{domain_id}",
    response_model=EmailDomainResponse,
    responses=merge_rate_limited_responses(
        {
            429: {
                "description": "The organization reached its daily confirm-mail limit for new forward addresses."
            }
        },
        GENERAL_RATE_LIMITED_RESPONSES,
    ),
)
async def patch_email_domain(
    domain_id: UUID,
    body: EmailDomainPatch,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailDomainResponse:
    """Edit hail-mail prefixes, the send switch, and/or inbound action.

    Four modes, mutually compatible:

    * **Prefix edit** (``local_prefix_workspace`` / ``local_prefix_name``):
      hail_mail rows only. The managed-cloud console writes here when
      an org admin changes the visible hail-mail address.
    * **Send switch** (``sends_enabled``): custom rows only. ``false``
      stops the domain from sending at all — it is skipped by sender
      selection and a send that names it explicitly is refused with 422.
    * **Inbound action edit** (``inbound_enabled`` / ``forward_to`` /
      ``forward_rate_per_hour``): any row kind.
    * **Agent route** (``email_agent_id`` / ``email_agent_scope``): any row
      kind. The agent must be in the organization and live; its first
      address turns on its Email.
    """
    stmt = select(EmailDomain).where(
        EmailDomain.id == domain_id,
        EmailDomain.organization_id == principal.organization_id,
    )
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="email domain not found",
        )

    updates: dict = {}

    # ---- prefix edits (hail_mail only) ----
    # A null or empty name prefix removes the name (a bare address). A custom
    # row has no name, so removing it there changes nothing.
    name_sent = body.name_prefix_sent
    if body.local_prefix_workspace is not None or (
        name_sent and (sd.kind == "hail_mail" or body.local_prefix_name is not None)
    ):
        if sd.kind != "hail_mail":
            sent = (
                "local_prefix_workspace"
                if body.local_prefix_workspace is not None
                else "local_prefix_name"
            )
            raise unprocessable(
                "prefix edits are only allowed on kind='hail_mail' rows",
                loc=["body", body.prefix_field(sent)],
            )
        new_workspace = body.local_prefix_workspace or sd.local_prefix_workspace
        head_changed = new_workspace != sd.local_prefix_workspace
        new_name = body.local_prefix_name if name_sent else sd.local_prefix_name
        assert new_workspace is not None
        _refuse_bare_role_address(
            new_workspace, new_name, body.prefix_field("local_prefix_name")
        )
        new_address = compose_hail_mail_address(new_workspace, new_name)
        if new_name is not None and new_name != sd.local_prefix_name:
            # The row lock orders this with an email inbox create or rename.
            await db.execute(
                select(EmailDomain.id).where(EmailDomain.id == sd.id).with_for_update()
            )
            clash = await db.execute(
                select(EmailInbox.id)
                .where(
                    EmailInbox.email_domain_id == sd.id,
                    EmailInbox.local_part == new_name,
                )
                .limit(1)
            )
            if clash.first() is not None:
                raise HTTPException(
                    status_code=http_status.HTTP_409_CONFLICT,
                    detail=(
                        f"{new_name!r} is the name of an email inbox on this "
                        "address; choose a different "
                        f"{body.prefix_field('local_prefix_name')}"
                    ),
                )
        updates["local_prefix_workspace"] = new_workspace
        updates["local_prefix_name"] = new_name
        updates["domain"] = new_address

    # ---- send switch (custom only) ----
    if body.sends_enabled is not None:
        if sd.kind != "custom":
            raise unprocessable(
                "sends_enabled is only allowed on kind='custom' rows; the "
                "hail-mail address is the fallback sender and always sends",
                loc=["body", "sends_enabled"],
            )
        updates["sends_enabled"] = body.sends_enabled

    # ---- inbound action edits (any kind) ----
    if body.inbound_enabled is not None:
        updates["inbound_enabled"] = body.inbound_enabled
    if body.forward_to is not None:
        updates["forward_to"] = body.forward_to or None
    if body.forward_rate_per_hour is not None:
        updates["forward_rate_per_hour"] = body.forward_rate_per_hour

    # ---- agent route (any kind) ----
    # Null clears the route, so "sent" is what counts here.
    if "email_agent_id" in body.model_fields_set:
        if body.email_agent_id is not None:
            agent = await email_route_agent(
                db,
                principal.organization_id,
                sd,
                body.email_agent_id,
                field="email_agent_id",
                inbound_enabled=updates.get("inbound_enabled", sd.inbound_enabled),
                sends_enabled=updates.get("sends_enabled", sd.sends_enabled),
            )
        updates["email_agent_id"] = body.email_agent_id
        # A new agent starts at members: an old "anyone" was chosen for the
        # agent before it, and a cleared or deleted route leaves it on the row.
        if body.email_agent_id not in (None, sd.email_agent_id):
            updates["email_agent_scope"] = "members"
    if body.email_agent_scope is not None:
        updates["email_agent_scope"] = body.email_agent_scope

    if not updates:
        return EmailDomainResponse.model_validate(sd)

    # Every forward address needs proof it wants the mail. A brand-new
    # address that is not a verified member login gets one confirm mail,
    # queued in this same transaction; re-saving a list sends nothing.
    issued: list[IssuedToken] = []
    if body.forward_to:
        try:
            issued = await sync_targets(db, sd.organization_id, body.forward_to)
        except PendingLimitExceeded as exc:
            raise unprocessable(
                f"too many unconfirmed forward addresses (max "
                f"{MAX_PENDING_TARGETS}); wait for confirmations or for their "
                "links to expire",
                loc=["body", "forward_to"],
            ) from exc
        except ConfirmBudgetExceeded as exc:
            raise HTTPException(
                status_code=http_status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
            ) from exc
    if issued:
        # Send through the org's hail-mail row, not necessarily ``sd``: the
        # console saves one list to every domain row, and a custom-domain row
        # carries no name prefix, so the mail would name the wrong sender.
        identity = await sending_identity(db, sd.organization_id) or sd
        sender = noreply_address(
            sd.organization_id,
            identity.local_prefix_name,
            settings.hail_mail_base_domain,
        )
        for item in issued:
            subject, text, html = render_forward_confirm(
                address=item.target.address,
                forwarder=sender,
                url=confirm_url(item.raw_token),
            )
            await enqueue_system_email(
                db,
                organization_id=sd.organization_id,
                email_domain_id=identity.id,
                from_address=sender,
                to=item.target.address,
                subject=subject,
                body_text=text,
                body_html=html,
                kind=SYSTEM_KIND_FORWARD_CONFIRM,
            )

    # After every refusal above (route checks, forward caps): see turn_email_on.
    email_turned_on: UUID | None = None
    if updates.get("email_agent_id") is not None and await turn_email_on(db, agent):
        email_turned_on = agent.id

    try:
        await db.execute(
            update(EmailDomain).where(EmailDomain.id == sd.id).values(**updates)
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if "local_prefix_workspace" in updates:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    taken_workspace_prefix_detail(
                        updates["local_prefix_workspace"],
                        body.prefix_field("local_prefix_workspace"),
                    )
                    if head_changed
                    else f"hail-mail address {updates['domain']!r} is already "
                    f"taken; choose a different {body.prefix_field('local_prefix_name')}"
                ),
            ) from exc
        raise unprocessable("patch violates a domain check constraint") from exc

    await db.refresh(sd)
    actor_user_id, actor_kind = actor_of(principal)
    audit_payload: dict[str, Any] = {"domain": sd.domain}
    if "email_agent_id" in updates:
        audit_payload["email_agent_id"] = (
            str(sd.email_agent_id) if sd.email_agent_id else None
        )
    if "email_agent_scope" in updates:
        audit_payload["email_agent_scope"] = sd.email_agent_scope
    if email_turned_on is not None:
        audit_payload["agent_email_enabled"] = True
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="email_domain.patch",
        resource_type="email_domain",
        resource_id=sd.id,
        payload=audit_payload,
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    if email_turned_on is not None:
        # The agent's own trail shows the change too, the same row an
        # agent edit writes.
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="agent.update",
            resource_type="agent",
            resource_id=email_turned_on,
            payload={"fields": ["email_enabled"]},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )

    return EmailDomainResponse.model_validate(sd)


# --------------------------------------------------------------------------- #
# POST /email-domains/{id}/verify
# --------------------------------------------------------------------------- #


@router.post(
    "/{domain_id}/verify",
    response_model=EmailDomainResponse,
)
async def verify_email_domain(
    domain_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    email_provider: Annotated[EmailProvider, Depends(get_email_provider)],
) -> EmailDomainResponse:
    """Re-poll the email provider for the current verification status.

    On-demand only — there is no background poller in v1. Operators /
    tenants hit this after publishing DNS to flip the row to ``verified``.
    Hail-mail rows are no-ops (they're already verified by construction).
    """
    stmt = select(EmailDomain).where(
        EmailDomain.id == domain_id,
        EmailDomain.organization_id == principal.organization_id,
    )
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="sender domain not found",
        )

    if sd.kind == "hail_mail":
        # Nothing to refresh — the parent identity is pre-verified. Still
        # audit-log the call so org admins can see who touched what.
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="email_domain.verify",
            resource_type="email_domain",
            resource_id=sd.id,
            payload={"domain": sd.domain, "status": sd.verification_status},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
        return EmailDomainResponse.model_validate(sd)

    try:
        identity = await email_provider.get_identity(sd.domain)
    except LookupError as exc:
        # Identity vanished provider-side (operator deleted it out-of-band).
        # Mark the row failed so the next POST /emails fails fast.
        await db.execute(
            update(EmailDomain)
            .where(EmailDomain.id == sd.id)
            .values(verification_status="failed")
        )
        await db.commit()
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="domain identity no longer exists with the email provider",
        ) from exc
    except Exception as exc:
        logger.warning(
            "ses get_identity failed for org=%s domain=%s",
            principal.organization_id,
            sd.domain,
            exc_info=True,
        )
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY,
            detail="email provider unavailable; try again shortly",
        ) from exc

    verified_at = (
        datetime.now(timezone.utc)
        if identity.verification_status == "verified" and sd.verified_at is None
        else sd.verified_at
    )
    new_status = identity.verification_status
    values = {
        "verification_status": new_status,
        "dns_records": custom_dns_records(sd.domain, identity.dkim_records),
        "mail_from_domain": identity.mail_from_domain,
        "mail_from_status": identity.mail_from_status,
        "verified_at": verified_at,
    }
    # Receiving turns on automatically once a custom domain verifies — no
    # separate toggle. Idempotent: re-verifying a row already True keeps it True.
    if sd.kind == "custom" and new_status == "verified":
        values["inbound_enabled"] = True
    await db.execute(
        update(EmailDomain).where(EmailDomain.id == sd.id).values(**values)
    )
    await db.commit()
    await db.refresh(sd)
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="email_domain.verify",
        resource_type="email_domain",
        resource_id=sd.id,
        payload={"domain": sd.domain, "status": sd.verification_status},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    # Check whether the receive MX is live.  Placed after commit so a DNS
    # error can't roll back the verified status we just persisted.
    try:
        receive_ready: bool | None = ses_inbound_host(
            settings.aws_region
        ) in await resolve_mx(sd.domain)
    except Exception:
        logger.warning(
            "receive-MX lookup failed for domain=%s; reporting receive_ready=null",
            sd.domain,
            exc_info=True,
        )
        receive_ready = None
    return EmailDomainResponse.model_validate(sd).model_copy(
        update={"receive_ready": receive_ready}
    )


# --------------------------------------------------------------------------- #
# DELETE /email-domains/{id}
# --------------------------------------------------------------------------- #


@router.delete(
    "/{domain_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_email_domain(
    domain_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    email_provider: Annotated[EmailProvider, Depends(get_email_provider)],
) -> Response:
    """Permanently remove a sender domain/identity.

    Irreversible — for a custom domain, also deletes the SES identity, so
    the domain can no longer send until re-registered and re-verified.
    Fails with 409 if any Email rows still reference this domain; delete
    or wait for those to age out first.
    """
    stmt = select(EmailDomain).where(
        EmailDomain.id == domain_id,
        EmailDomain.organization_id == principal.organization_id,
    )
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="sender domain not found",
        )

    # Pre-check linked emails (ON DELETE RESTRICT) before touching SES, so a
    # caller with linked rows gets a clean 409 without an SES round-trip. The
    # IntegrityError catch below covers the race between this check and commit.
    linked_stmt = select(Email.id).where(Email.email_domain_id == sd.id).limit(1)
    if (await db.execute(linked_stmt)).scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                f"sender domain {sd.domain!r} has linked emails; delete those "
                "rows first (or wait for retention) before deleting the sender"
            ),
        )

    # Snapshot id+domain BEFORE the delete; SQLAlchemy may expire the
    # attributes on `sd` after `await db.delete(sd)` completes.
    deleted_id = sd.id
    deleted_kind = sd.kind
    deleted_domain = sd.domain

    # DB first, then SES — a provider failure can't strand the row pointing
    # at a vanished identity.
    await db.delete(sd)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                f"sender domain {deleted_domain!r} has linked emails; delete "
                "those rows first before deleting the sender"
            ),
        ) from exc

    if deleted_kind == "custom":
        # Custom domains are globally unique (one org per domain — see the
        # email_domains_custom_domain_global_uq index), so deleting the
        # caller's row always means no other org still uses this SES identity.
        try:
            await email_provider.delete_identity(deleted_domain)
        except Exception:
            logger.warning(
                "ses delete_identity failed after DB delete for org=%s domain=%s "
                "(SES identity may be orphaned)",
                principal.organization_id,
                deleted_domain,
                exc_info=True,
            )

    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="email_domain.delete",
        resource_type="email_domain",
        resource_id=deleted_id,
        payload={"kind": deleted_kind, "domain": deleted_domain},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


__all__ = ["get_email_provider", "router"]
