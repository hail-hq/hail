"""Integrations: connect the workspace's own tools for its agents.

GET    /integrations/catalog?q=                   integrations matching a name
POST   /integrations/{provider}/connect-session   token for the Nango Connect UI
POST   /integrations/{provider}/connections       save the connection it made
GET    /integrations/connections                  the workspace's connections
DELETE /integrations/connections/{id}             disconnect

Nango keeps the sign-in (hailhq.core.integrations.nango). A connection is
saved only when Nango says it carries this workspace's tag. A new
connection needs a plan that includes integrations (Pro, Business,
Enterprise; hailhq.core.plans.FEATURE_TIERS) and room under the plan's
number of connected tools (hailhq.core.plans.connected_tool_limit); an
existing one stays visible, keeps working while the plan includes
integrations, and can be disconnected on any plan. Agents use it through
the tools their ``integration_tools`` list names (hailhq.core.agent_tools.connected).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Final
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.core.agent_tools.registry import integration_tools
from hailhq.core.db import get_session, key_lock
from hailhq.core.integrations import calendar, catalog, highlevel, nango
from hailhq.core.integrations.store import delete_connection, workspace_connection
from hailhq.core.models import IntegrationConnection
from hailhq.core.plans import connected_tool_limit, plan_allows
from hailhq.core.schemas import (
    IntegrationCatalogItem,
    IntegrationCatalogResponse,
    IntegrationConnectionCreate,
    IntegrationConnectionListResponse,
    IntegrationConnectionResponse,
    IntegrationConnectSession,
)
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/integrations",
    tags=["integrations"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

NEEDS_PLAN: Final = (
    "Integrations come with the Pro, Business and Enterprise plans. "
    "Choose a plan in the console under Billing."
)
NOT_SET_UP: Final = "Integrations are not available on this server right now."
UNREACHABLE: Final = "The sign-in service could not be reached. Try again."
NOT_READY: Final = "This tool cannot be connected yet. Try again later."
NOT_YOURS: Final = "This connection was not made from this workspace. Connect again."
WHOLE_AGENCY: Final = (
    "This sign-in covers a whole agency, not one business account. Connect "
    "again as a user of the business account your agents work for."
)
UNKNOWN: Final = "Unknown integration."
BUSY: Final = "Another save of this connection is running. Reload the page."
NO_ROOM: Final = (
    "The workspace's plan does not include it, or has no room for another "
    "connected tool."
)


def _full(limit: int) -> str:
    return (
        f"This workspace can have up to {limit} connected tools, and it has "
        "that many. Choose a bigger plan in the console under Billing to "
        "connect more."
    )


def _integration(provider: str) -> catalog.Integration:
    found = catalog.get_integration(provider)
    if found is None:
        raise HTTPException(status_code=404, detail=UNKNOWN)
    return found


def _tool_names(provider: str) -> list[str]:
    return [t.name for t in integration_tools() if t.name.startswith(f"{provider}_")]


def _out(row: IntegrationConnection) -> IntegrationConnectionResponse:
    integration = _integration(row.provider)
    return IntegrationConnectionResponse(
        id=row.id,
        provider=row.provider,
        provider_name=integration.name,
        auth_method=row.auth_method,  # type: ignore[arg-type]
        account=row.account,
        tools=_tool_names(row.provider),
        created_at=row.created_at,
    )


async def _needs_plan(db: AsyncSession, principal: Principal) -> None:
    if not await plan_allows(db, principal.organization_id, "integrations"):
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=NEEDS_PLAN
        )


async def _room_left(db: AsyncSession, principal: Principal, provider: str) -> None:
    """Refuse a new tool when the workspace has as many connected tools as
    its plan allows. A reconnect to a tool it already has passes, so an
    expired sign-in can always be renewed."""
    limit = await connected_tool_limit(db, principal.organization_id)
    if limit is None:
        return
    # Only tools the catalog still has: the list shows only those, so a row
    # the customer cannot see or disconnect never takes a place.
    providers = {
        p
        for p in (
            await db.execute(
                select(IntegrationConnection.provider).where(
                    IntegrationConnection.organization_id == principal.organization_id
                )
            )
        )
        .scalars()
        .all()
        if catalog.get_integration(p)
    }
    if provider not in providers and len(providers) >= limit:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=_full(limit)
        )


def _needs_nango() -> None:
    if not nango.configured():
        raise HTTPException(status_code=503, detail=NOT_SET_UP)


async def _drop(connection_id: str, integration_key: str) -> None:
    """Delete a sign-in Hail will not keep. Best effort: a failure is logged,
    and an account closing deletes every sign-in with the workspace's tag."""
    try:
        await nango.delete_connection(connection_id, integration_key)
    except (nango.NangoError, nango.NangoNotConfigured) as exc:
        logger.warning("integrations: unsaved sign-in not deleted (%s)", exc)


# How each tool without a subdomain gives its account's name.
_ACCOUNT_NAMES: Final = {
    **dict.fromkeys(calendar.PROVIDERS, calendar.account_name),
    highlevel.PROVIDER: highlevel.account_name,
}
# Seconds the save waits for the account's name: it only labels the
# connection, so a slow answer leaves the label empty.
ACCOUNT_SECONDS: Final = 3.0


# Seconds the save waits for the sign-in service to write a new sign-in's
# details, and between two looks.
DETAILS_SECONDS: Final = 5.0
DETAILS_POLL_SECONDS: Final = 0.5


async def _business_account(
    found: nango.NangoConnection, body: IntegrationConnectionCreate
) -> str:
    """The one business account the sign-in covers, or "" for a whole agency.
    Nango writes these details in the background after the sign-in window
    closes, all in one write: with none of them yet, look again. Raises
    ``NangoError`` when they never come."""
    config = found.connection_config
    try:
        async with asyncio.timeout(DETAILS_SECONDS):
            while not (config.get("companyId") or highlevel.location_id(config)):
                await asyncio.sleep(DETAILS_POLL_SECONDS)
                config = (
                    await nango.get_connection(body.connection_id, body.integration_key)
                ).connection_config
    except TimeoutError as exc:
        raise nango.NangoError(0, "the sign-in has no account details") from exc
    return highlevel.location_id(config)


async def _account_name(provider: str, body: IntegrationConnectionCreate) -> str:
    """The account's name or email address, read through the new sign-in.
    Best effort: empty when the tool does not answer in time."""
    conn = IntegrationConnection(
        provider=provider,
        nango_integration=body.integration_key,
        nango_connection_id=body.connection_id,
    )
    # ValueError: a success answer that is not JSON (``nango.proxy`` parses
    # it). The sign-in is saved either way, never left unsaved in Nango.
    try:
        async with asyncio.timeout(ACCOUNT_SECONDS):
            name = await _ACCOUNT_NAMES[provider](conn)
    except (
        TimeoutError,
        ValueError,
        nango.NangoError,
        calendar.CalendarError,
        highlevel.CrmError,
    ) as exc:
        logger.warning("integrations: %s account name not read (%s)", provider, exc)
        return ""
    return " ".join(name.split())[:200]


async def _audit(
    principal: Principal, action: str, resource_id: UUID, payload: dict
) -> None:
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action=action,
        resource_type="integration_connection",
        resource_id=resource_id,
        payload=payload,
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )


@router.get("/catalog", operation_id="searchIntegrations")
async def search_integrations(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100, description="Name of the tool.")] = "",
) -> IntegrationCatalogResponse:
    """Integrations whose name starts with ``q`` (at least 2 characters)."""
    found = catalog.search(q)
    connected = set(
        (
            await db.execute(
                select(IntegrationConnection.provider).where(
                    IntegrationConnection.organization_id == principal.organization_id
                )
            )
        )
        .scalars()
        .all()
    )
    # Give the database connection back first: a slow Nango must not hold the
    # ones other requests need.
    await db.commit()
    ready = await asyncio.gather(
        *(
            nango.integration_ready(
                principal.organization_id, list(i.nango_integrations)
            )
            for i in found
        )
    )
    return IntegrationCatalogResponse(
        items=[
            IntegrationCatalogItem(
                id=i.id,
                name=i.name,
                category=i.category,
                description=i.description,
                connected=i.id in connected,
                ready=is_ready,
            )
            for i, is_ready in zip(found, ready, strict=True)
        ]
    )


@router.post(
    "/{provider}/connect-session",
    status_code=201,
    operation_id="createIntegrationConnectSession",
    responses={
        403: {"description": NO_ROOM},
        503: {"description": "Integrations are not set up on this server."},
    },
)
async def create_connect_session(
    provider: str,
    response: Response,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IntegrationConnectSession:
    """A short-lived token for the sign-in window, where you sign in to the
    tool (with the tool, or with an API token).

    Then save the connection it made with POST
    /integrations/{provider}/connections."""
    integration = _integration(provider)
    await _needs_plan(db, principal)
    # Before the sign-in window: a refusal after it would make the customer
    # sign in for nothing. The save checks again under the lock.
    await _room_left(db, principal, provider)
    _needs_nango()
    try:
        session = await nango.create_connect_session(
            principal.organization_id, list(integration.nango_integrations)
        )
    except nango.NangoError as exc:
        if nango.integration_missing(exc):
            # Staff have not set this tool up in Nango yet.
            raise HTTPException(status_code=503, detail=NOT_READY) from exc
        raise HTTPException(status_code=502, detail=UNREACHABLE) from exc
    response.headers["Cache-Control"] = "no-store"
    return IntegrationConnectSession(token=session.token, expires_at=session.expires_at)


@router.post(
    "/{provider}/connections",
    status_code=201,
    operation_id="createIntegrationConnection",
    responses={
        403: {"description": NO_ROOM},
        409: {"description": "The connection is saved elsewhere."},
        422: {"description": "The connection is not this workspace's."},
    },
)
async def create_connection(
    provider: str,
    body: IntegrationConnectionCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IntegrationConnectionResponse:
    """Save the connection the sign-in window made. It replaces the
    workspace's earlier connection to the same tool."""
    integration = _integration(provider)
    auth_method = catalog.auth_method_of(integration, body.integration_key)
    if auth_method is None:
        raise HTTPException(status_code=422, detail=UNKNOWN)
    _needs_nango()
    try:
        found = await nango.get_connection(body.connection_id, body.integration_key)
    except nango.NangoError as exc:
        if exc.status in (400, 404):
            raise HTTPException(status_code=422, detail=NOT_YOURS) from exc
        raise HTTPException(status_code=502, detail=UNREACHABLE) from exc
    if found.tags.get(nango.ORG_TAG) != str(principal.organization_id):
        raise HTTPException(status_code=422, detail=NOT_YOURS)
    # From here the sign-in is this workspace's: a refused or failed save
    # deletes it, so no unused token stays stored.
    if not await plan_allows(db, principal.organization_id, "integrations"):
        await _drop(body.connection_id, body.integration_key)
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=NEEDS_PLAN
        )
    if provider == highlevel.PROVIDER:
        # As in the search: no database connection held while Nango answers.
        await db.commit()
        try:
            location = await _business_account(found, body)
        except nango.NangoError as exc:
            await _drop(body.connection_id, body.integration_key)
            raise HTTPException(status_code=502, detail=UNREACHABLE) from exc
        if not location:
            # Its tools act in one business account: this sign-in could run
            # none.
            await _drop(body.connection_id, body.integration_key)
            raise HTTPException(status_code=422, detail=WHOLE_AGENCY)
    account = str(found.connection_config.get("subdomain") or "").strip()
    if not account and provider in _ACCOUNT_NAMES:
        # As in the search: no database connection held while the tool
        # answers.
        await db.commit()
        account = await _account_name(provider, body)
    # One save at a time per workspace: a double connect event must not
    # insert twice.
    await key_lock(db, f"integrations:{principal.organization_id}")
    row = await workspace_connection(db, principal.organization_id, provider)
    replaced: tuple[str, str] | None = None
    if row is None:
        try:
            await _room_left(db, principal, provider)
        except HTTPException:
            # Release the lock and the database connection before the
            # sign-in service answers.
            await db.rollback()
            await _drop(body.connection_id, body.integration_key)
            raise
        row = IntegrationConnection(
            organization_id=principal.organization_id,
            provider=provider,
            auth_method=auth_method,
            nango_integration=body.integration_key,
            nango_connection_id=body.connection_id,
            account=account,
        )
        db.add(row)
    else:
        old_ids = (row.nango_connection_id, row.nango_integration)
        if old_ids != (body.connection_id, body.integration_key):
            replaced = old_ids
        row.auth_method = auth_method
        row.nango_integration = body.integration_key
        row.nango_connection_id = body.connection_id
        row.account = account
        row.updated_at = func.now()
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        await _drop(body.connection_id, body.integration_key)
        raise HTTPException(status_code=409, detail=BUSY) from exc
    await db.refresh(row)
    if replaced is not None:
        # Only once the new connection is saved: the old sign-in is no
        # longer used. A failure leaves it in the sign-in service only.
        try:
            await nango.delete_connection(*replaced)
        except (nango.NangoError, nango.NangoNotConfigured) as exc:
            logger.warning(
                "integrations: old connection of %s not deleted (%s); "
                "delete it in the sign-in service by hand",
                principal.organization_id,
                exc,
            )
    await _audit(
        principal,
        "integration_connection.create",
        row.id,
        {"provider": provider, "auth_method": auth_method},
    )
    return _out(row)


@router.get("/connections", operation_id="listIntegrationConnections")
async def list_connections(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IntegrationConnectionListResponse:
    """The workspace's connections, newest first."""
    rows = (
        (
            await db.execute(
                select(IntegrationConnection)
                .where(
                    IntegrationConnection.organization_id == principal.organization_id
                )
                .order_by(
                    IntegrationConnection.created_at.desc(),
                    IntegrationConnection.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return IntegrationConnectionListResponse(
        items=[_out(r) for r in rows if catalog.get_integration(r.provider)]
    )


@router.delete(
    "/connections/{connection_id}",
    status_code=204,
    operation_id="deleteIntegrationConnection",
    responses={
        404: {"description": "No such connection in this workspace."},
        503: {"description": "Integrations are not set up on this server."},
    },
)
async def disconnect(
    connection_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Disconnect: the stored sign-in is deleted and agents stop using the
    tool's tools."""
    # Same lock as a save: a reconnect saved meanwhile is read here.
    await key_lock(db, f"integrations:{principal.organization_id}")
    row = await db.get(IntegrationConnection, connection_id, populate_existing=True)
    if row is None or row.organization_id != principal.organization_id:
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        await delete_connection(db, row)
    except nango.NangoNotConfigured as exc:
        raise HTTPException(status_code=503, detail=NOT_SET_UP) from exc
    except nango.NangoError as exc:
        raise HTTPException(status_code=502, detail=UNREACHABLE) from exc
    await db.commit()
    await _audit(
        principal,
        "integration_connection.delete",
        connection_id,
        {"provider": row.provider},
    )
    return Response(status_code=204)
