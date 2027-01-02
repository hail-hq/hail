"""``/call-settings``: the workspace's call settings, the same ones the
console's Call settings page saves.

The organization comes from the caller's credentials, never from the path
or body. The handlers are a thin auth-and-scope layer over the console's
internal routes (``routes/internal/call_settings.py``): the same read, the
same AI line check and the same save, so the console and the API cannot
drift apart.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal, organization_member_role
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.internal.call_settings import (
    AiLineIn,
    check_recording_available,
    get_call_settings,
    put_ai_disclosure_line,
    save_call_settings,
)
from hailhq.core.db import get_session
from hailhq.core.schemas import CallSettingsResponse, CallSettingsUpdate
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(
    prefix="/call-settings",
    tags=["call-settings"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)


async def _view(db: AsyncSession, principal: Principal) -> dict:
    saved = await get_call_settings(principal.organization_id, db)
    return {
        "follow_caller_language": saved["follow_caller_language"],
        "recording_enabled": saved["recording_enabled"],
        "recording_available": saved["recording_available"],
        "recording_retention_days": saved["recording_retention_days"],
        "transcript_enabled": saved["transcript_enabled"],
        "transcript_retention_days": saved["transcript_retention_days"],
        # The saved limit; null when the workspace uses the default.
        "max_duration_seconds": (
            None if saved["uses_default"] else saved["max_duration_seconds"]
        ),
        "default_max_duration_seconds": saved["default_max_duration_seconds"],
        "ai_disclosure_line": saved["ai_disclosure_line"],
    }


async def _require_admin(db: AsyncSession, principal: Principal) -> None:
    """403 unless the caller is a workspace owner or admin, as in the
    console, or the self-hosted shared key."""
    if principal.auth_kind == "shared":
        return
    role = await organization_member_role(
        db, principal.organization_id, principal.user_id
    )
    if role not in ("owner", "admin"):
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail="Only workspace owners and admins can change call settings.",
        )


@router.get("", response_model=CallSettingsResponse, operation_id="get_call_settings")
async def read_call_settings(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Read the workspace's call settings: caller language, recording,
    transcripts, time limit and AI line.

    An agent's own setting and a call's own value win over each of these.
    """
    return await _view(db, principal)


@router.patch(
    "", response_model=CallSettingsResponse, operation_id="update_call_settings"
)
async def update_call_settings(
    body: CallSettingsUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Change the workspace's call settings. Only the fields you send change.

    Workspace owners and admins only (403 otherwise). An AI line that does
    not tell the person they are talking to an AI is refused (422), and so
    is a new line while the check cannot run (503); nothing is saved then.
    Turning recording on where the server cannot record is refused (409).
    New calls use the new settings; live calls keep theirs.
    """
    await _require_admin(db, principal)
    sent = body.model_fields_set
    org = principal.organization_id
    values = {
        name: getattr(body, name) for name in sent if name != "ai_disclosure_line"
    }
    # Before the AI line is saved, so a refused request saves nothing.
    check_recording_available(values)
    if "ai_disclosure_line" in sent:
        await put_ai_disclosure_line(org, AiLineIn(line=body.ai_disclosure_line), db)
    await save_call_settings(db, org, values)
    if sent:
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=org,
            api_key_id=principal.api_key_id,
            action="call_settings.update",
            resource_type="call_settings",
            resource_id=None,
            payload={"fields": sorted(sent)},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
    return await _view(db, principal)
