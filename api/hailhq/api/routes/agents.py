"""CRUD for agents: the saved brain a number answers with.

POST   /agents          create
GET    /agents          list (newest first)
GET    /agents/{id}     detail
PATCH  /agents/{id}     partial update
DELETE /agents/{id}     delete; numbers whose call flow can no longer answer are unregistered first
POST   /agents/{id}/rotate-tool-secret   new HTTP tool signing secret, shown once

Numbers pick their agent on ``PATCH /numbers/{id}`` (``voice_agent_id``,
``sms_agent_id``). ``POST /calls`` places outbound calls with ``agent_id``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.api.routes.email_inboxes import (
    agent_email_inboxes,
    audit_agent_inbox,
    give_agent_inbox,
)
from hailhq.api.routes.numbers import NOT_CONFIGURED
from hailhq.core import inbound_routing
from hailhq.core.agent_tools.registry import (
    integration_tool_names,
    known_tool_names,
    unlisted_tool_names,
)
from hailhq.core.ai_line_check import CustomLineRefused, check_custom_line
from hailhq.core.call_flows import (
    InboundNotConfigured,
    flow_can_answer,
    numbers_using,
    refresh_number_ids,
)
from hailhq.core.call_summary_email import (
    SummaryRecipientsInvalid,
    drop_departed_members,
    validate_summary_recipients,
)
from hailhq.core.db import get_session, org_lock
from hailhq.core.disclosure import clean_ai_line
from hailhq.core.handover import (
    HandoverInvalid,
    HandoverItem,
    load_handover,
    prune_departed_members,
    replace_handover,
    validate_handover,
)
from hailhq.core.http_tools import (
    HttpToolRefused,
    load_http_tools,
    new_tool_secret,
    replace_http_tools,
)
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Agent, EmailDomain, EmailInbox, PhoneNumber
from hailhq.core.provider_config import (
    own_tts_key_provider,
    provider_cipher,
    workspace_voice_language,
)
from hailhq.core.schemas import (
    AgentCreate,
    AgentListResponse,
    AgentResponse,
    AgentUpdate,
    HandoverContactOut,
    HttpToolIn,
    NoEmailInboxReason,
    VoiceConfig,
)
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.url_guard import UnsafeUrlError, assert_public_https_url
from hailhq.core.voice_catalog import VoiceNeedsOwnKey, with_voice_provider
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/agents", tags=["agents"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

_CONFLICT = {
    409: {
        "description": (
            "An agent with this name already exists, or a handover contact "
            "changed while saving."
        )
    },
}


async def _load_owned(
    db: AsyncSession, agent_id: UUID, org_id: UUID, *, for_update: bool = False
) -> Agent:
    """The organization's agent, else 404. ``for_update`` locks the row and
    reloads it (after the AI line check, which ends the transaction; the
    agent can be deleted meanwhile)."""
    query = select(Agent).where(Agent.id == agent_id, Agent.organization_id == org_id)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    agent = (await db.execute(query)).scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="agent not found"
        )
    return agent


def _check_tools(tools: list[str] | None) -> list[str] | None:
    """Unknown tool names fail here, not on the first call that uses the
    agent. Returns the list without the tools no list holds."""
    if tools is None:
        return None
    known = known_tool_names()
    unknown = sorted(set(tools) - known)
    if unknown:
        raise unprocessable(
            f"unknown tools: {', '.join(unknown)}", loc=["body", "tools"]
        )
    unlisted = unlisted_tool_names()
    return [t for t in tools if t not in unlisted]


def _check_integration_tools(names: list[str] | None) -> list[str] | None:
    """Unknown names fail here. Returns the list without repeats, in order."""
    if names is None:
        return None
    unknown = sorted(set(names) - integration_tool_names())
    if unknown:
        raise unprocessable(
            f"unknown integration tools: {', '.join(unknown)}",
            loc=["body", "integration_tools"],
        )
    return list(dict.fromkeys(names))


def _with_handover_tool(
    tools: list[str] | None, has_handover: bool
) -> list[str] | None:
    """Keep ``transfer_call`` in an explicit tools list exactly when the agent
    has handover contacts (the console applies the same rule). ``None``
    (every tool) is left alone. Returns a new list."""
    if tools is None:
        return None
    rest = [t for t in tools if t != "transfer_call"]
    if not has_handover:
        return rest
    return list(tools) if "transfer_call" in tools else [*tools, "transfer_call"]


async def _check_handover(
    db: AsyncSession,
    org_id: UUID,
    items,
    unchanged: frozenset[str] = frozenset(),
) -> list[HandoverItem]:
    parsed = [HandoverItem(i.contact_id, i.note.strip()) for i in items]
    for index, item in enumerate(parsed):
        if not item.note:
            raise unprocessable(
                "note must not be blank", loc=["body", "handover_contacts", index]
            )
    try:
        await validate_handover(db, org_id, parsed, unchanged)
    except HandoverInvalid as exc:
        loc: list = ["body", "handover_contacts"]
        if exc.index is not None:
            loc.append(exc.index)
        raise unprocessable(str(exc), loc=loc) from exc
    return parsed


async def _check_summary_to(
    db: AsyncSession,
    org_id: UUID,
    ids: list[str],
    unchanged: frozenset[str] = frozenset(),
) -> None:
    try:
        await validate_summary_recipients(db, org_id, ids, unchanged)
    except SummaryRecipientsInvalid as exc:
        loc: list = ["body", "call_summary_to"]
        if exc.index is not None:
            loc.append(exc.index)
        raise unprocessable(str(exc), loc=loc) from exc


async def _check_http_tools(items: list[HttpToolIn] | None) -> None:
    """Each URL must resolve to public addresses now; the agent checks again
    on every request. The lookups run side by side."""
    items = items or []
    results = await asyncio.gather(
        *(asyncio.to_thread(assert_public_https_url, item.url) for item in items),
        return_exceptions=True,
    )
    for index, result in enumerate(results):
        if isinstance(result, UnsafeUrlError):
            raise unprocessable(
                str(result), loc=["body", "http_tools", index, "url"]
            ) from result
        if isinstance(result, BaseException):
            raise result


def _no_secret_key() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="this server cannot store HTTP tools: HAIL_PROVIDER_SECRET_KEY is not set",
    )


async def _respond(
    db: AsyncSession,
    agents: list[Agent],
    *,
    http_tool_secret: str | None = None,
    no_email_inbox_reason: NoEmailInboxReason | None = None,
) -> list[AgentResponse]:
    ids = [a.id for a in agents]
    links = await load_handover(db, ids)
    tools = await load_http_tools(db, ids)
    inboxes = await agent_email_inboxes(db, ids)
    return [
        AgentResponse.model_validate(a).model_copy(
            update={
                "handover_contacts": [
                    HandoverContactOut(**link) for link in links.get(a.id, [])
                ],
                "http_tools": tools.get(a.id, []),
                "http_tool_secret": http_tool_secret,
                "email_inboxes": inboxes.get(a.id, []),
                "no_email_inbox_reason": no_email_inbox_reason,
            }
        )
        for a in agents
    ]


def _save_conflict(exc: IntegrityError) -> HTTPException:
    """409 for a failed save: a duplicate name, or a handover contact that was
    deleted or relinked by another request between the check and the commit."""
    if "agents_org_name_uq" in str(exc.orig):
        detail = "an agent with this name already exists"
    else:
        detail = "a handover contact changed while saving; try again"
    return HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=detail)


async def _saved_voice(
    db: AsyncSession,
    organization_id: UUID,
    voice_config: VoiceConfig,
    saved: dict | None = None,
) -> VoiceConfig:
    """The voice config with its provider; 422 for a voice that needs a key."""
    try:
        return await with_voice_provider(
            voice_config,
            saved,
            own_key_provider=await own_tts_key_provider(db, organization_id),
            workspace_language=await workspace_voice_language(db, organization_id),
        )
    except VoiceNeedsOwnKey as exc:
        raise HTTPException(422, str(exc)) from exc


async def checked_ai_line(
    db: AsyncSession,
    line: str | None,
    saved: str | None = None,
    saved_flag: bool | None = False,
) -> bool | None:
    """422 for a custom AI line that does not say the person is talking to
    an AI (or holds markup the voicebot would cut), 503 when the check could
    not run (see ``check_custom_line``). Returns whether the line says the
    call is recorded (None: the line is the ``saved`` one, keep its stored
    answer ``saved_flag``).
    Ends the session's transaction before the model call, so the request
    holds no pooled connection while it waits; nothing is written before
    it (rows read so far stay loaded: ``expire_on_commit=False``). The
    caller locks its row again afterwards and passes the answer through
    :func:`flag_to_store`."""
    if db.in_transaction():
        await db.commit()
    try:
        return await check_custom_line(line, saved, saved_flag)
    except CustomLineRefused as exc:
        if exc.unchecked:
            raise HTTPException(
                http_status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
            ) from exc
        raise unprocessable(
            str(exc), loc=["body", "ai_disclosure_line"], reason=exc.reason
        ) from exc


def flag_to_store(
    tells_recording: bool | None, line: str | None, stored_line: str | None
) -> bool | None:
    """The ``ai_disclosure_line_tells_recording`` to write with ``line``,
    given the line stored now (read under a row lock after the check):
    the check's answer, else (None, an unchanged line) keep the stored flag
    while the stored line is still the one the check compared, else False.
    Another save between the read and the lock could have changed the line,
    and a stored flag must never outlive its line. None: write nothing."""
    if tells_recording is not None:
        return tells_recording
    if (clean_ai_line(line) or "").strip() == (
        clean_ai_line(stored_line) or ""
    ).strip():
        return None
    return False


@router.post(
    "",
    response_model=AgentResponse,
    status_code=http_status.HTTP_201_CREATED,
    responses=_CONFLICT,
)
async def create_agent(
    body: AgentCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AgentResponse:
    """Create an agent. Route numbers to it with PATCH /numbers/{id}, or
    place calls with it via ``agent_id`` on POST /calls.

    An agent with email_enabled true gets its own email inbox, named after
    the agent, on the workspace's own domain or else its Hail mail address.
    The response's email_inboxes holds its address; when there is none,
    no_email_inbox_reason says why."""
    tools = _check_tools(body.tools)
    integration = _check_integration_tools(body.integration_tools) or []
    await _check_http_tools(body.http_tools)
    tells_recording = await checked_ai_line(db, body.ai_disclosure_line)
    handover = await _check_handover(
        db, principal.organization_id, body.handover_contacts
    )
    await _check_summary_to(db, principal.organization_id, body.call_summary_to)
    agent = Agent(
        organization_id=principal.organization_id,
        name=body.name,
        system_prompt=body.system_prompt,
        first_message=body.first_message,
        ai_disclosure=body.ai_disclosure,
        follow_caller_language=body.follow_caller_language,
        recording_enabled=body.recording_enabled,
        ai_disclosure_line=body.ai_disclosure_line,
        ai_disclosure_line_tells_recording=bool(tells_recording),
        voice_config=(
            await _saved_voice(db, principal.organization_id, body.voice_config)
        ).model_dump(mode="json"),
        tools=_with_handover_tool(tools, bool(handover)),
        max_duration_seconds=body.max_duration_seconds,
        handover_max_duration_seconds=body.handover_max_duration_seconds,
        voice_enabled=body.voice_enabled,
        sms_enabled=body.sms_enabled,
        email_enabled=body.email_enabled,
        knowledge=body.knowledge,
        leave_voicemail=body.leave_voicemail,
        integration_tools=integration,
        call_summary_to=body.call_summary_to,
        call_summary_since=datetime.now(timezone.utc) if body.call_summary_to else None,
        status=body.status,
    )
    if body.email_enabled:
        # The lock ``give_agent_inbox`` takes, held before any row is written.
        # A route that takes it first (deleting a contact) then never waits
        # on a row written here while this request waits on the lock.
        await org_lock(db, principal.organization_id)
    db.add(agent)
    try:
        await db.flush()
        await replace_handover(db, agent.id, handover)
        secret = await replace_http_tools(db, agent, body.http_tools)
        # Its own email inbox, so it answers email with no further step.
        made = await give_agent_inbox(db, agent)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _save_conflict(exc) from exc
    except SecretKeyMissing as exc:
        await db.rollback()
        raise _no_secret_key() from exc
    await db.refresh(agent)
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="agent.create",
        resource_type="agent",
        resource_id=agent.id,
        payload={"name": agent.name, "ai_disclosure": agent.ai_disclosure},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    await audit_agent_inbox(principal, made)
    return (
        await _respond(
            db, [agent], http_tool_secret=secret, no_email_inbox_reason=made.reason
        )
    )[0]


@router.get("", response_model=AgentListResponse)
async def list_agents(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AgentListResponse:
    """List the organization's agents, newest first."""
    rows = (
        (
            await db.execute(
                select(Agent)
                .where(Agent.organization_id == principal.organization_id)
                .order_by(Agent.created_at.desc(), Agent.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return AgentListResponse(items=await _respond(db, list(rows)))


@router.get("/prompt-templates", include_in_schema=False)
async def get_prompt_templates(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> None:
    """Retired disclosure endpoint. Keep before /{agent_id} for old clients."""
    raise HTTPException(
        status_code=410, detail="Prompt templates are no longer available."
    )


@router.get("/{agent_id}", response_model=AgentResponse)
async def get_agent(
    agent_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AgentResponse:
    """Fetch one agent by id, including its instructions and voice settings."""
    agent = await _load_owned(db, agent_id, principal.organization_id)
    return (await _respond(db, [agent]))[0]


@router.patch("/{agent_id}", response_model=AgentResponse, responses=_CONFLICT)
async def update_agent(
    agent_id: UUID,
    body: AgentUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AgentResponse:
    """Change some fields. Fields left out keep their value.

    ``null`` clears first_message, ai_disclosure_line, tools,
    max_duration_seconds or handover_max_duration_seconds. Live calls keep the
    settings they started with. ``handover_contacts`` replaces the list; ``[]``
    clears it and ``null`` leaves it."""
    agent = await _load_owned(db, agent_id, principal.organization_id)
    changes = body.model_dump(exclude_unset=True)
    tells_recording = None
    if "ai_disclosure_line" in changes:
        tells_recording = await checked_ai_line(
            db,
            changes["ai_disclosure_line"],
            agent.ai_disclosure_line,
            agent.ai_disclosure_line_tells_recording,
        )
        # The check ended the transaction: read the row again, locked until
        # this save commits, so the flag written matches the line stored.
        agent = await _load_owned(
            db, agent_id, principal.organization_id, for_update=True
        )
        tells_recording = flag_to_store(
            tells_recording, changes["ai_disclosure_line"], agent.ai_disclosure_line
        )
    changes.pop("handover_contacts", None)
    changes.pop("http_tools", None)
    if "tools" in changes:
        changes["tools"] = _check_tools(changes["tools"])
    if "integration_tools" in changes:
        if changes["integration_tools"] is None:
            changes.pop("integration_tools")
        else:
            changes["integration_tools"] = _check_integration_tools(
                changes["integration_tools"]
            )
    await _check_http_tools(body.http_tools)
    if "call_summary_to" in changes:
        if changes["call_summary_to"] is None:
            changes.pop("call_summary_to")
        else:
            await _check_summary_to(
                db,
                principal.organization_id,
                changes["call_summary_to"],
                frozenset(agent.call_summary_to),
            )
            if changes["call_summary_to"] == list(agent.call_summary_to):
                changes.pop("call_summary_to")  # the console resends the list
            elif not agent.call_summary_to:
                # Summaries start now: calls from before the list existed get
                # none. A change to a list already on keeps the mark, so a
                # call that ended moments ago still reaches the people kept.
                changes["call_summary_since"] = datetime.now(timezone.utc)
    for field in (
        "name",
        "system_prompt",
        "ai_disclosure",
        "follow_caller_language",
        "voice_config",
        "voice_enabled",
        "sms_enabled",
        "email_enabled",
        "knowledge",
        "leave_voicemail",
        "status",
    ):
        if field in changes and changes[field] is None:
            # Not nullable; a null here means "leave it". Storing None in the
            # JSONB voice_config column would write JSON null and break every
            # read of the agent and every call it answers.
            changes.pop(field)
    if "voice_config" in changes:
        voice_config = await _saved_voice(
            db, principal.organization_id, body.voice_config, agent.voice_config
        )
        changes["voice_config"] = voice_config.model_dump(mode="json")
    # Validate before any attribute is set: the validation queries would
    # autoflush a pending name change outside the conflict handler below.
    items = None
    if body.handover_contacts is not None:
        # Contacts already linked are not re-checked: the console sends the
        # whole list on every save, and an old link whose number later went
        # on the DNC list must not block an unrelated edit. /handover checks
        # again before every dial.
        linked = frozenset(
            c["contact_id"]
            for c in (await load_handover(db, [agent.id])).get(agent.id, [])
        )
        items = await _check_handover(
            db, principal.organization_id, body.handover_contacts, linked
        )
    if "tools" in changes or items is not None:
        # Same rule as create, on the values the agent will have after this.
        tools = changes.get("tools", agent.tools)
        if items is not None:
            has_handover = bool(items)
        else:
            has_handover = bool((await load_handover(db, [agent.id])).get(agent.id))
        synced = _with_handover_tool(tools, has_handover)
        if synced != tools or "tools" in changes:
            changes["tools"] = synced
    if changes or items is not None or body.http_tools is not None:
        # Every save drops people who left, as prune_departed_members does.
        # From the row as it is now, locked: another save may have changed
        # the list since this one read it.
        if "call_summary_to" not in changes:
            await db.refresh(agent, ["call_summary_to"], with_for_update=True)
        listed = changes.get("call_summary_to", list(agent.call_summary_to))
        present = await drop_departed_members(db, principal.organization_id, listed)
        if present != listed:
            changes["call_summary_to"] = present
    for field, value in changes.items():
        setattr(agent, field, value)
    if tells_recording is not None:
        agent.ai_disclosure_line_tells_recording = tells_recording
    if items is not None:
        changes["handover_contacts"] = True
    if body.http_tools is not None:
        changes["http_tools"] = True
    secret = None
    if changes:
        agent.updated_at = datetime.now(timezone.utc)
        try:
            if items is not None:
                await replace_handover(db, agent.id, items)
            else:
                await prune_departed_members(db, agent.id)
            if body.http_tools is not None:
                secret = await replace_http_tools(db, agent, body.http_tools)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise _save_conflict(exc) from exc
        except SecretKeyMissing as exc:
            await db.rollback()
            raise _no_secret_key() from exc
        except HttpToolRefused as exc:
            await db.rollback()
            raise unprocessable(
                str(exc), loc=["body", "http_tools", exc.index, *exc.loc]
            ) from exc
        await db.refresh(agent)
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="agent.update",
            resource_type="agent",
            resource_id=agent.id,
            payload={"fields": sorted(changes)},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
    return (await _respond(db, [agent], http_tool_secret=secret))[0]


@router.post(
    "/{agent_id}/rotate-tool-secret",
    response_model=AgentResponse,
    responses={503: {"description": "HAIL_PROVIDER_SECRET_KEY is not set."}},
)
async def rotate_tool_secret(
    agent_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AgentResponse:
    """Make a new secret for this agent's HTTP tool requests.

    The response's ``http_tool_secret`` is the only time it is shown. The old
    secret stops signing at once; live calls keep the one they started with."""
    agent = await _load_owned(db, agent_id, principal.organization_id)
    secret = new_tool_secret()
    try:
        agent.http_tool_secret_encrypted = provider_cipher().encrypt(secret)
    except SecretKeyMissing as exc:
        raise _no_secret_key() from exc
    agent.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(agent)
    actor_user_id, actor_kind = actor_of(principal)
    # Log the rotation only, never the secret.
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="agent.rotate_tool_secret",
        resource_type="agent",
        resource_id=agent.id,
        payload={},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return (await _respond(db, [agent], http_tool_secret=secret))[0]


@router.delete(
    "/{agent_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    responses={
        502: {
            "description": "A number could not be taken off incoming calls; the agent was not deleted. Try again in a few minutes."
        },
        503: {
            "description": "A number must be taken off incoming calls and this server is not set up for them; nothing was deleted."
        },
    },
)
async def delete_agent(
    agent_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> Response:
    """Delete an agent.

    Its steps in call flows lose their agent, and a number whose call flow can
    no longer answer is unregistered for inbound calls first and rings out
    again. Numbers that routed texts to it go back to webhooks only. Addresses
    it answered stop getting replies."""
    agent = await _load_owned(db, agent_id, principal.organization_id)
    org_id = principal.organization_id
    # Numbers this request unregistered, each committed in its own pass.
    done: list[UUID] = []
    while True:
        # The org lock is the one flow saves and PATCH /numbers/{id} take.
        # Each pass holds it from the lookup to its commit, and the final
        # pass holds it from "nothing left to unregister" to the delete, so
        # no number starts using this agent in between.
        await org_lock(db, org_id)
        # Found before the delete: the database then clears the agent from
        # the flow steps and the number columns, so nothing matches after.
        flow_ids = await numbers_using(db, organization_id=org_id, agent_id=agent_id)
        numbers = (
            (
                await db.execute(
                    select(PhoneNumber)
                    .where(
                        PhoneNumber.organization_id == org_id,
                        or_(
                            PhoneNumber.answered_by(agent_id),
                            PhoneNumber.id.in_(flow_ids),
                        ),
                    )
                    .order_by(PhoneNumber.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        # A number with no flow whose voice_agent_id is this agent is
        # re-checked too: with no flow it cannot answer.
        refresh_ids = {n.id for n in numbers if n.voice_agent_id == agent_id}
        refresh_ids.update(flow_ids)
        pending = None
        for number in numbers:
            if (
                number.id in refresh_ids
                and number.inbound_registered_at is not None
                and not await flow_can_answer(db, number, without_agent=agent_id)
            ):
                pending = number
                break
        if pending is None:
            break
        # LiveKit is only touched to unregister a number: a server without
        # LiveKit settings still deletes an agent no registered number needs.
        if lk is None:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=NOT_CONFIGURED,
            )
        # Read these first: rollback expires the row, and reading an expired
        # attribute on an async session raises.
        e164, pending_id = pending.e164, pending.id
        try:
            await inbound_routing.unregister(db, lk, pending)
        except inbound_routing.InboundRoutingError as exc:
            await db.rollback()
            logger.warning(
                "agent %s delete: unregister of number %s failed stage=%s",
                agent_id,
                pending_id,
                exc.stage,
                exc_info=True,
            )
            # The agent stays, so the numbers unregistered in earlier passes
            # can answer again: register them again. Best effort: the helper
            # logs each failure, and a retry of the delete finishes the job.
            if done:
                try:
                    await refresh_number_ids(db, lk, done)
                except Exception:
                    logger.warning(
                        "agent %s delete: re-register after a failed pass failed",
                        agent_id,
                        exc_info=True,
                    )
            raise HTTPException(
                status_code=http_status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"Could not update incoming calls for {e164}. "
                    "Try again in a few minutes."
                ),
            ) from exc
        # Commit per number: the carrier and LiveKit work is already done.
        await db.commit()
        done.append(pending_id)
    # The foreign keys clear the routes. The audit row keeps the record.
    email_routes = await db.scalar(
        select(func.count(EmailDomain.id)).where(EmailDomain.email_agent_id == agent_id)
    ) + await db.scalar(
        select(func.count(EmailInbox.id)).where(EmailInbox.email_agent_id == agent_id)
    )
    detached = len(numbers)
    await db.delete(agent)
    await db.commit()
    # Safety net: the numbers that needed it are unregistered above. This
    # re-checks each one under its lock and only logs what it cannot do.
    try:
        # Only takes answering away: a number unregistered meanwhile stays so.
        failed = await refresh_number_ids(db, lk, refresh_ids, allow_register=False)
    except InboundNotConfigured:
        # Ends the transaction, and with it the workspace lock it took.
        await db.rollback()
        logger.warning(
            "agent %s deleted; numbers not re-checked: no LiveKit settings", agent_id
        )
        failed = []
    if failed:
        logger.warning(
            "agent %s deleted; %d numbers failed their inbound re-check",
            agent_id,
            len(failed),
        )
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="agent.delete",
        resource_type="agent",
        resource_id=agent_id,
        payload={"numbers_detached": detached, "email_routes_detached": email_routes},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)
