"""Effective call limits for the authenticated console backend."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.disclosure import DEFAULT_INBOUND_LINE, DEFAULT_OUTBOUND_LINE
from hailhq.core.models import OrganizationCallSettings
from hailhq.core.schemas import blank_to_none
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(
    prefix="/internal",
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)


@router.get("/orgs/{organization_id}/call-settings")
async def get_call_settings(
    organization_id: UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    override = await db.get(OrganizationCallSettings, organization_id)
    default = default_call_limit_seconds()
    seconds = override.max_duration_seconds if override else None
    return {
        # Effective value: on unless the workspace turned it off.
        "recording_enabled": (override.recording_enabled if override else None)
        is not False,
        "recording_available": settings.hail_recording_enabled,
        "recording_confirmed": bool(override and override.recording_confirmed_at),
        "recording_retention_days": (
            override.recording_retention_days if override else None
        )
        or settings.hail_recording_retention_days,
        "max_duration_seconds": seconds or default,
        "default_max_duration_seconds": default,
        "uses_default": seconds is None,
        # Workspace AI line template ('{org}' = the organization name); null
        # means the built-in line for the call's direction. An inbound agent
        # with a first message and no custom line says the shorter
        # AFTER_GREETING_LINE inside that message instead. A line of only
        # spaces is not set, as on a call.
        "ai_disclosure_line": blank_to_none(
            override.ai_disclosure_line if override else None
        ),
        "default_ai_disclosure_lines": {
            "outbound": DEFAULT_OUTBOUND_LINE,
            "inbound": DEFAULT_INBOUND_LINE,
        },
    }
