"""Shared bodies for the per-channel suppression routes.

Used by ``GET/DELETE /v1/calls/suppressions``, ``GET/DELETE
/v1/sms/suppressions`` and ``GET/DELETE /v1/emails/suppressions``. Each
lists only the org's own rows for one channel and deletes through
``remove_suppression``, which never touches platform-wide rows
(``organization_id IS NULL``). A removal is audited
(``suppression.delete``): it lets sends to someone who opted out go again.
The person's number or address sits under ``payload["to"]``, the key
``hailhq.core.dsar.lookup_recipient`` searches, so a privacy request finds it.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal
from hailhq.api.pagination import fetch_cursor_page
from hailhq.core.compliance_gate import normalize_recipient, remove_suppression
from hailhq.core.models import Suppression
from hailhq.core.schemas import SuppressionListResponse, SuppressionResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def list_channel_suppressions(
    db: AsyncSession,
    *,
    organization_id: UUID,
    channel: str,
    cursor: str | None,
    limit: int,
) -> SuppressionListResponse:
    """One page of the org's suppressions on ``channel``, newest first."""
    stmt = select(Suppression).where(
        Suppression.organization_id == organization_id,
        Suppression.channel == channel,
    )
    rows, next_cursor = await fetch_cursor_page(
        db,
        stmt,
        Suppression.created_at,
        Suppression.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )
    return SuppressionListResponse(
        items=[SuppressionResponse.model_validate(r) for r in rows],
        next_cursor=next_cursor,
    )


async def delete_channel_suppression(
    db: AsyncSession, *, principal: Principal, recipient: str, channel: str
) -> None:
    """Delete the org's rows for ``recipient`` on ``channel``, commit, and
    audit who removed it and how it was added (``source``).

    Raises 404 when the org has no such row.
    """
    organization_id = principal.organization_id
    normalized = normalize_recipient(recipient)
    source = await db.scalar(
        select(Suppression.source).where(
            Suppression.organization_id == organization_id,
            Suppression.recipient == normalized,
            Suppression.channel == channel,
        )
    )
    removed = await remove_suppression(
        db, organization_id=organization_id, recipient=recipient, channel=channel
    )
    if not removed:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="suppression not found"
        )
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=organization_id,
        api_key_id=principal.api_key_id,
        action="suppression.delete",
        resource_type="suppression",
        resource_id=None,
        payload={"channel": channel, "to": normalized, "source": source},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
