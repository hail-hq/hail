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

A new agent that answers email gets one by itself, named after it
(``give_agent_inbox``, called by POST /agents).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

from anyascii import anyascii
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.email_domains import (
    email_route_agent,
    new_hail_mail_row,
    refuse_unready_domain,
    turn_email_on,
)
from hailhq.core.db import get_session, org_lock
from hailhq.core.email_sender import inbox_address
from hailhq.core.hail_mail import OPERATOR_MAILBOXES
from hailhq.core.models import Agent, EmailDomain, EmailInbox
from hailhq.core.plans import email_inbox_limit
from hailhq.core.schemas import (
    AgentEmailInbox,
    EmailAgentScope,
    EmailInboxCreate,
    EmailInboxListResponse,
    EmailInboxPatch,
    EmailInboxResponse,
    NoEmailInboxReason,
)
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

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


async def _limit_reached(db: AsyncSession, organization_id: UUID) -> int | None:
    """The workspace's limit of email inboxes when it has that many, else
    None. Call under ``org_lock``, so two creations cannot both take the last
    place."""
    limit = await email_inbox_limit(db, organization_id)
    if limit is None:
        return None
    count = await db.scalar(
        select(func.count(EmailInbox.id)).where(
            EmailInbox.organization_id == organization_id
        )
    )
    return limit if (count or 0) >= limit else None


# The longest name an email inbox can have (``LOCAL_PREFIX``).
_NAME_MAX = 20
# The name of an email inbox whose agent's name has no letter or digit.
_PLAIN_NAME = "agent"
# Who may write to the email inbox a new agent gets by itself: anyone, so the
# agent answers the people it is there for from its first mail. An email
# inbox made by hand keeps the route's own default (``EmailInboxCreate``).
NEW_AGENT_INBOX_SCOPE: EmailAgentScope = "anyone"


def _valid_name(name: str) -> str | None:
    """``name`` as POST /email-domains/{id}/inboxes would store it, or None
    when that route would refuse it: one rule for every email inbox name."""
    try:
        return EmailInboxCreate(name=name).name
    except ValidationError:
        return None


def inbox_name_for(agent_name: str) -> str:
    """An agent's name as the name of its email inbox: its letters and digits
    in lowercase Latin letters, every run of anything else one '-'. Accents
    fold to their letter and other scripts are written in Latin letters. A
    name with no letter or digit (only symbols or emoji) gives a plain name."""
    # An apostrophe joins what it sits in: "O'Neil" is "oneil".
    joined = re.sub(r"['’ʼ`]", "", agent_name)
    # Letters, marks and digits only, so a symbol never turns into a word.
    kept = "".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in joined)
    plain = re.sub(r"['`]", "", anyascii(kept)).lower()
    name = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:_NAME_MAX].strip("-")
    return _valid_name(name) or _PLAIN_NAME


def _numbered(name: str, n: int) -> str:
    """``name`` for n = 1, else ``name-n``, cut so the number still fits."""
    if n == 1:
        return name
    suffix = f"-{n}"
    return name[: _NAME_MAX - len(suffix)].rstrip("-") + suffix


@dataclass(frozen=True)
class NewAgentInbox:
    """What ``give_agent_inbox`` did: the email inbox and its domain, or the
    reason there is none."""

    domain: EmailDomain | None = None
    inbox: EmailInbox | None = None
    # False for an email inbox that was there with no agent.
    created: bool = False
    # True when the workspace's hail-mail address was made here too.
    domain_created: bool = False
    reason: NoEmailInboxReason | None = None


async def _agent_domain(
    db: AsyncSession, organization_id: UUID
) -> tuple[EmailDomain, bool]:
    """Where a new agent's email inbox goes, its row locked: the workspace's
    own domain when an agent may answer its mail (``refuse_unready_domain``,
    as for an email inbox made by hand), else its hail-mail address. Oldest
    first. A workspace with no hail-mail address gets one here, as on its
    first send; the flag says so."""
    rows = (
        (
            await db.execute(
                select(EmailDomain)
                .where(EmailDomain.organization_id == organization_id)
                .order_by(EmailDomain.created_at, EmailDomain.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for sd in rows:
        if sd.kind != "custom":
            continue
        try:
            refuse_unready_domain(
                sd,
                field="agent_id",
                inbound_enabled=sd.inbound_enabled,
                sends_enabled=sd.sends_enabled,
            )
        except HTTPException:
            continue
        return sd, False
    for sd in rows:
        if sd.kind == "hail_mail":
            return sd, False
    sd = new_hail_mail_row(organization_id)
    try:
        async with db.begin_nested():
            db.add(sd)
            await db.flush()
    except IntegrityError:
        # A first send or the workspace's setup made the address at the same
        # moment, without this lock: use that row (``resolve_hail_mail_sender``
        # does the same). None: another workspace holds the prefix.
        made = (
            await db.execute(
                select(EmailDomain)
                .where(
                    EmailDomain.organization_id == organization_id,
                    EmailDomain.kind == "hail_mail",
                )
                .order_by(EmailDomain.created_at, EmailDomain.id)
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if made is None:
            raise
        return made, False
    return sd, True


async def _new_agent_inbox(db: AsyncSession, agent: Agent) -> NewAgentInbox:
    org = agent.organization_id
    # The same locks as POST /email-domains/{id}/inboxes, so the two never
    # pick one name at the same moment.
    await org_lock(db, org)
    sd, domain_created = await _agent_domain(db, org)
    existing = {
        row.local_part: row
        for row in (
            await db.execute(
                select(EmailInbox).where(EmailInbox.email_domain_id == sd.id)
                # Rows as the database has them now: deleting an agent
                # clears its email inboxes there, not in this session.
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    base = inbox_name_for(agent.name)
    # Every name of one base is taken at most once per email inbox, so the
    # count of rows bounds the search.
    for n in range(1, len(existing) + len(OPERATOR_MAILBOXES) + 3):
        name = _valid_name(_numbered(base, n))
        if name is None or name in OPERATOR_MAILBOXES:
            continue
        if sd.kind == "hail_mail" and name == sd.local_prefix_name:
            # The address's own name (``_refuse_taken_name``).
            continue
        inbox = existing.get(name)
        if inbox is None:
            break
        if n > 1 or inbox.email_agent_id is not None or agent.status != "live":
            # Only the agent's own name is taken over, never a numbered one.
            # One that has an agent is never touched. A paused agent takes
            # over none either: it would stop the address being answered.
            continue
        # Left with no agent (its agent was deleted). Read it again, locked:
        # DELETE /email-inboxes/{id} does not wait on the locks held here.
        inbox = (
            await db.execute(
                select(EmailInbox)
                .where(EmailInbox.id == inbox.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if inbox is None:
            # Deleted a moment ago: the name is free.
            break
        if inbox.email_agent_id is None:
            # This agent answers it now, for the senders the email inbox was
            # set to answer.
            inbox.email_agent_id = agent.id
            inbox.updated_at = datetime.now(timezone.utc)
            await db.flush()
            return NewAgentInbox(sd, inbox, domain_created=domain_created)
    else:
        # The domain stays: a hail-mail address made here is kept and audited.
        return NewAgentInbox(sd, domain_created=domain_created, reason="unavailable")
    if await _limit_reached(db, org) is not None:
        return NewAgentInbox(sd, domain_created=domain_created, reason="plan_limit")
    inbox = EmailInbox(
        organization_id=org,
        email_domain_id=sd.id,
        local_part=name,
        email_agent_id=agent.id,
        email_agent_scope=NEW_AGENT_INBOX_SCOPE,
    )
    db.add(inbox)
    await db.flush()
    return NewAgentInbox(sd, inbox, created=True, domain_created=domain_created)


async def give_agent_inbox(db: AsyncSession, agent: Agent) -> NewAgentInbox:
    """Give a new agent its own email inbox, named after it, so it answers
    email with no further step. Call in the transaction that creates the
    agent, after its row is flushed; the caller commits.

    A name an agent's email inbox on the domain already has gets a number:
    ``front-desk-2``. An email inbox of that name with no agent is connected
    to this agent instead, and keeps who it answers. One made here answers
    anyone (``NEW_AGENT_INBOX_SCOPE``).

    The agent is created all the same when it gets none: created with Email
    off, the plan allows no more email inboxes, or one could not be made now.
    Never raises: the work runs in its own savepoint, so an error here leaves
    the agent as it was."""
    if not agent.email_enabled:
        return NewAgentInbox(reason="email_off")
    try:
        async with db.begin_nested():
            return await _new_agent_inbox(db, agent)
    except Exception:
        # Any error: the agent is created with or without its email inbox.
        logger.warning("no email inbox made for new agent %s", agent.id, exc_info=True)
        return NewAgentInbox(reason="unavailable")


async def audit_agent_inbox(principal: Principal, made: NewAgentInbox) -> None:
    """The audit lines of the email inbox a new agent got: the one a
    hand-made or hand-changed email inbox writes, marked ``with_agent``."""
    if made.domain is None:
        return
    if made.domain_created:
        # The line POST /email-domains writes for a hail-mail address.
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="email_domain.create",
            resource_type="email_domain",
            resource_id=made.domain.id,
            payload={
                "kind": "hail_mail",
                "domain": made.domain.domain,
                "with_agent": True,
            },
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
    if made.inbox is None:
        return
    await _audit(
        principal,
        # A takeover is logged as the change PATCH /email-inboxes/{id} logs.
        "email_inbox.create" if made.created else "email_inbox.patch",
        made.inbox.id,
        {
            "email_domain_id": str(made.domain.id),
            "name": made.inbox.local_part,
            "agent_id": str(made.inbox.email_agent_id),
            "agent_scope": made.inbox.email_agent_scope,
            "with_agent": True,
        },
    )


async def agent_email_inboxes(
    db: AsyncSession, agent_ids: list[UUID]
) -> dict[UUID, list[AgentEmailInbox]]:
    """The email inboxes each agent answers, oldest first."""
    out: dict[UUID, list[AgentEmailInbox]] = {}
    if not agent_ids:
        return out
    rows = await db.execute(
        select(EmailInbox, EmailDomain)
        .join(EmailDomain, EmailDomain.id == EmailInbox.email_domain_id)
        .where(EmailInbox.email_agent_id.in_(agent_ids))
        .order_by(EmailInbox.created_at, EmailInbox.id)
    )
    for inbox, sd in rows:
        out.setdefault(inbox.email_agent_id, []).append(
            AgentEmailInbox(
                id=inbox.id,
                address=inbox_address(sd, inbox.local_part),
                agent_scope=inbox.email_agent_scope,
            )
        )
    return out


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
        403: {"description": "The workspace's plan does not allow another one."},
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
    Returns 409 when the name is taken.
    """
    org = principal.organization_id
    # One creation at a time per workspace, so two cannot both take the last place.
    await org_lock(db, org)
    sd = await _domain(db, org, domain_id, lock=True)
    limit = await _limit_reached(db, org)
    if limit is not None:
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
