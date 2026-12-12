"""Routes for email inboxes: named addresses on one email domain, each answered
by its own agent.

GET    /email-domains/{id}/inboxes — the domain's email inboxes (org-scoped).
POST   /email-domains/{id}/inboxes — create one.
PATCH  /email-inboxes/{id}         — rename it, or change its agent or scope.
DELETE /email-inboxes/{id}         — delete it.

An email inbox is ``<workspace>+<name>@<base>`` on the hail-mail address, or
``<name>@<domain>`` on a custom domain. Mail to it goes to its agent under its
scope; with no agent there, the domain's own agent answers, as for any other
address on the domain (``hailhq.core.email_agent.email_route``). Forwarding
and the send switch stay on the domain.

The workspace's plan sets how many email inboxes it may create
(``hailhq.core.plans.email_inbox_limit``).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.email_domains import email_route_agent, turn_email_on
from hailhq.core.db import get_session, org_lock
from hailhq.core.email_sender import inbox_address
from hailhq.core.models import Agent, EmailDomain, EmailInbox
from hailhq.core.plans import email_inbox_limit
from hailhq.core.schemas import (
    EmailInboxCreate,
    EmailInboxListResponse,
    EmailInboxPatch,
    EmailInboxResponse,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["email-inboxes"], responses=GENERAL_RATE_LIMITED_RESPONSES)


def _response(sd: EmailDomain, inbox: EmailInbox) -> EmailInboxResponse:
    return EmailInboxResponse(
        id=inbox.id,
        email_domain_id=inbox.email_domain_id,
        name=inbox.local_part,
        address=inbox_address(sd, inbox.local_part),
        agent_id=inbox.email_agent_id,
        agent_scope=inbox.email_agent_scope,  # type: ignore[arg-type]
        created_at=inbox.created_at,
    )


async def _domain(
    db: AsyncSession, organization_id: UUID, domain_id: UUID, *, lock: bool = False
) -> EmailDomain:
    """The organization's email domain, 404 otherwise. ``lock`` holds its row
    until the transaction ends, so a name check here and the address's own
    name edit (PATCH /email-domains/{id}) run one after the other."""
    stmt = select(EmailDomain).where(
        EmailDomain.id == domain_id, EmailDomain.organization_id == organization_id
    )
    if lock:
        stmt = stmt.with_for_update()
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="email domain not found",
        )
    return sd


async def _inbox(db: AsyncSession, organization_id: UUID, inbox_id: UUID) -> EmailInbox:
    stmt = select(EmailInbox).where(
        EmailInbox.id == inbox_id, EmailInbox.organization_id == organization_id
    )
    inbox = (await db.execute(stmt)).scalar_one_or_none()
    if inbox is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="email inbox not found",
        )
    return inbox


async def _refuse_taken_name(
    db: AsyncSession, sd: EmailDomain, name: str, *, exclude: UUID | None = None
) -> None:
    """409 when ``name`` is the hail-mail address's own name, or another email
    inbox on ``sd`` has it. Call with the domain row locked."""
    if sd.kind == "hail_mail" and name == sd.local_prefix_name:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                f"{name!r} is the name of the address itself; choose a "
                "different name for the email inbox"
            ),
        )
    stmt = select(EmailInbox.id).where(
        EmailInbox.email_domain_id == sd.id, EmailInbox.local_part == name
    )
    if exclude is not None:
        stmt = stmt.where(EmailInbox.id != exclude)
    if (await db.execute(stmt.limit(1))).first() is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"this email domain already has an email inbox named {name!r}",
        )


async def _agent_for(
    db: AsyncSession, organization_id: UUID, sd: EmailDomain, agent_id: UUID
) -> Agent:
    return await email_route_agent(
        db,
        organization_id,
        sd,
        agent_id,
        field="agent_id",
        inbound_enabled=sd.inbound_enabled,
        sends_enabled=sd.sends_enabled,
    )


async def _audit(
    principal: Principal,
    action: str,
    inbox_id: UUID,
    payload: dict[str, Any],
    agent_turned_on: UUID | None = None,
) -> None:
    actor_user_id, actor_kind = actor_of(principal)
    if agent_turned_on is not None:
        payload = {**payload, "agent_email_enabled": True}
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action=action,
        resource_type="email_inbox",
        resource_id=inbox_id,
        payload=payload,
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    if agent_turned_on is not None:
        # The agent's own trail shows the change too, as an agent edit does.
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="agent.update",
            resource_type="agent",
            resource_id=agent_turned_on,
            payload={"fields": ["email_enabled"]},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )


@router.get(
    "/email-domains/{domain_id}/inboxes",
    response_model=EmailInboxListResponse,
)
async def list_email_inboxes(
    domain_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailInboxListResponse:
    """List the email inboxes of one email domain, oldest first.

    Org-scoped: returns 404 for a domain of another organization.
    """
    sd = await _domain(db, principal.organization_id, domain_id)
    rows = (
        (
            await db.execute(
                select(EmailInbox)
                .where(EmailInbox.email_domain_id == sd.id)
                .order_by(EmailInbox.created_at, EmailInbox.id)
            )
        )
        .scalars()
        .all()
    )
    return EmailInboxListResponse(items=[_response(sd, row) for row in rows])


@router.post(
    "/email-domains/{domain_id}/inboxes",
    response_model=EmailInboxResponse,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        403: {"description": "The workspace reached its plan's email inbox limit."},
        409: {"description": "The name is taken on this email domain."},
    },
)
async def create_email_inbox(
    domain_id: UUID,
    body: EmailInboxCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailInboxResponse:
    """Create an email inbox on an email domain, answered by its own agent.

    On the hail-mail address it is <workspace>+<name>@<base>; on a custom
    domain, <name>@<domain>. Mail to it goes to agent_id under agent_scope.
    With no agent, the domain's own agent answers. Replies go out from the
    email inbox's address, and a send may use it as its from address.
    Returns 409 when the name is taken, and 403 when the workspace has as
    many email inboxes as its plan allows.
    """
    org = principal.organization_id
    # One creation at a time per workspace, so two cannot both take the last place.
    await org_lock(db, org)
    sd = await _domain(db, org, domain_id, lock=True)
    limit = await email_inbox_limit(db, org)
    if limit is not None:
        count = await db.scalar(
            select(func.count(EmailInbox.id)).where(EmailInbox.organization_id == org)
        )
        if (count or 0) >= limit:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail=(
                    f"This workspace can have up to {limit} email inboxes, and "
                    "it has that many. A bigger plan allows more."
                ),
            )
    await _refuse_taken_name(db, sd, body.name)
    agent = (
        await _agent_for(db, org, sd, body.agent_id)
        if body.agent_id is not None
        else None
    )
    turned_on = agent is not None and await turn_email_on(db, agent)
    inbox = EmailInbox(
        organization_id=org,
        email_domain_id=sd.id,
        local_part=body.name,
        email_agent_id=body.agent_id,
        email_agent_scope=body.agent_scope,
    )
    db.add(inbox)
    await db.commit()
    await db.refresh(inbox)
    await _audit(
        principal,
        "email_inbox.create",
        inbox.id,
        {
            "email_domain_id": str(sd.id),
            "name": inbox.local_part,
            "agent_id": str(body.agent_id) if body.agent_id else None,
            "agent_scope": inbox.email_agent_scope,
        },
        agent.id if turned_on and agent is not None else None,
    )
    return _response(sd, inbox)


@router.patch(
    "/email-inboxes/{inbox_id}",
    response_model=EmailInboxResponse,
    responses={409: {"description": "The name is taken on this email domain."}},
)
async def patch_email_inbox(
    inbox_id: UUID,
    body: EmailInboxPatch,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailInboxResponse:
    """Rename an email inbox, or change its agent or who it answers.

    agent_id null clears the agent: the domain's own agent then answers mail
    to it. A new agent starts at 'members' unless agent_scope is sent.
    Org-scoped: returns 404 for an email inbox of another organization.
    """
    org = principal.organization_id
    inbox = await _inbox(db, org, inbox_id)
    sd = await _domain(db, org, inbox.email_domain_id, lock=True)
    updates: dict[str, Any] = {}
    if body.name is not None and body.name != inbox.local_part:
        await _refuse_taken_name(db, sd, body.name, exclude=inbox.id)
        updates["local_part"] = body.name
    agent = None
    if "agent_id" in body.model_fields_set:
        if body.agent_id is not None:
            agent = await _agent_for(db, org, sd, body.agent_id)
        updates["email_agent_id"] = body.agent_id
        # A new agent starts at members: an old "anyone" was chosen for the
        # agent before it.
        if body.agent_id not in (None, inbox.email_agent_id):
            updates["email_agent_scope"] = "members"
    if body.agent_scope is not None:
        updates["email_agent_scope"] = body.agent_scope
    if not updates:
        return _response(sd, inbox)
    turned_on = (
        agent is not None
        and agent.id != inbox.email_agent_id
        and await turn_email_on(db, agent)
    )
    for key, value in updates.items():
        setattr(inbox, key, value)
    inbox.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(inbox)
    payload: dict[str, Any] = {}
    if "local_part" in updates:
        payload["name"] = inbox.local_part
    if "email_agent_id" in updates:
        payload["agent_id"] = (
            str(inbox.email_agent_id) if inbox.email_agent_id else None
        )
    if "email_agent_scope" in updates:
        payload["agent_scope"] = inbox.email_agent_scope
    await _audit(
        principal,
        "email_inbox.patch",
        inbox.id,
        payload,
        agent.id if turned_on and agent is not None else None,
    )
    return _response(sd, inbox)


@router.delete(
    "/email-inboxes/{inbox_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_email_inbox(
    inbox_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Permanently delete an email inbox. Cannot be undone.

    Mail to its address then goes to the domain's own agent, like any other
    address on the domain. Emails it received stay, without their email inbox.
    Org-scoped: returns 404 for an email inbox of another organization.
    """
    inbox = await _inbox(db, principal.organization_id, inbox_id)
    name, domain_id = inbox.local_part, inbox.email_domain_id
    await db.delete(inbox)
    await db.commit()
    await _audit(
        principal,
        "email_inbox.delete",
        inbox_id,
        {"email_domain_id": str(domain_id), "name": name},
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)
