"""Effective call limits for the authenticated console backend, the save
of the workspace AI line (checked like an agent's line), and the workspace
switch that lets calls without an agent follow the caller's language."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status
from hailhq.api.routes.agents import checked_ai_line, flag_to_store
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.disclosure import (
    AFTER_GREETING_LINE,
    BUILT_IN_LINES,
    DEFAULT_INBOUND_LINE,
    DEFAULT_OUTBOUND_LINE,
    clean_ai_line,
)
from hailhq.core.models import OrganizationCallSettings
from hailhq.core.schemas import _AGENT_LINE_MAX, blank_to_none
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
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
        # Null: recordings are kept while the account is open. A workspace
        # with no saved settings gets the server's period.
        "recording_retention_days": (
            override.recording_retention_days
            if override
            else settings.hail_recording_retention_days
        ),
        # Effective value: kept unless the workspace turned it off.
        "transcript_enabled": (override.transcript_enabled if override else None)
        is not False,
        # Null: kept transcripts and summaries stay while the account is open.
        "transcript_retention_days": (
            override.transcript_retention_days if override else None
        ),
        "max_duration_seconds": seconds or default,
        "default_max_duration_seconds": default,
        "uses_default": seconds is None,
        # Calls without an agent answer in the caller's language when they
        # speak another one. Off unless the workspace turned it on; an
        # agent's calls use the agent's own setting.
        "follow_caller_language": bool(override and override.follow_caller_language),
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
            # What an inbound agent with a first message and no custom line
            # says inside that message, so the console can show it.
            "after_greeting": AFTER_GREETING_LINE,
        },
        # The same lines in every language a call can speak, keyed by
        # language code, so the console shows and plays the line a call in
        # that language says. A code not listed speaks the English lines.
        "built_in_ai_lines": {
            code: {
                "outbound": lines.outbound,
                "inbound": lines.inbound,
                "after_greeting": lines.after_greeting,
            }
            for code, lines in BUILT_IN_LINES.items()
        },
    }


class AiLineIn(BaseModel):
    # The workspace AI line template; null, empty or only spaces returns to
    # the built-in line.
    line: str | None = Field(default=None, max_length=_AGENT_LINE_MAX)

    _clean = field_validator("line", mode="before")(clean_ai_line)


@router.put("/orgs/{organization_id}/call-settings/ai-disclosure-line")
async def put_ai_disclosure_line(
    organization_id: UUID,
    body: AiLineIn,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Save the workspace AI line. A line that does not tell the person they
    are talking to an AI is refused (422), and so is any new line while the
    check cannot run (503); the line saved before stays."""
    line = blank_to_none(body.line)
    if line is not None:
        line = line.strip()
    override = await db.get(OrganizationCallSettings, organization_id)
    saved = override.ai_disclosure_line if override else None
    saved_flag = override.ai_disclosure_line_tells_recording if override else False
    tells_recording = await checked_ai_line(db, line, saved, saved_flag)
    # The check ended the transaction: lock the row (when there is one) and
    # read the line stored now, so the flag written matches it.
    stored = await db.scalar(
        select(OrganizationCallSettings.ai_disclosure_line)
        .where(OrganizationCallSettings.organization_id == organization_id)
        .with_for_update()
    )
    tells_recording = flag_to_store(tells_recording, line, stored)
    values: dict = {"ai_disclosure_line": line}
    if tells_recording is not None:
        values["ai_disclosure_line_tells_recording"] = tells_recording
    await db.execute(
        pg_insert(OrganizationCallSettings)
        .values(organization_id=organization_id, **_new_row(values))
        .on_conflict_do_update(
            index_elements=[OrganizationCallSettings.organization_id],
            set_=values,
        )
    )
    await db.commit()
    return {"ai_disclosure_line": line}


def _new_row(values: dict) -> dict:
    """``values`` for a workspace's first settings row. A save that does not
    name the recording period starts the row with the server's, never with
    NULL, which keeps recordings while the account is open."""
    return {
        "recording_retention_days": settings.hail_recording_retention_days,
        **values,
    }


def check_recording_available(values: dict) -> None:
    """409 when ``values`` turn recording on where this server cannot
    record."""
    if values.get("recording_enabled") and not settings.hail_recording_enabled:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "Recording is turned off on this server. Its admin turns it "
                "on with HAIL_RECORDING_ENABLED."
            ),
        )


async def save_call_settings(
    db: AsyncSession, organization_id: UUID, values: dict
) -> None:
    """Upsert the given workspace call settings and commit; columns not in
    ``values`` keep their saved value. Saving ``recording_enabled`` marks
    the recording choice as made (``recording_confirmed_at``), as the
    console does. Turning recording on where this server cannot record is
    refused (409) and saves nothing."""
    check_recording_available(values)
    values = dict(values)
    if "recording_enabled" in values:
        values["recording_confirmed_at"] = func.now()
    if not values:
        return
    await db.execute(
        pg_insert(OrganizationCallSettings)
        .values(organization_id=organization_id, **_new_row(values))
        .on_conflict_do_update(
            index_elements=[OrganizationCallSettings.organization_id],
            set_=values,
        )
    )
    await db.commit()


class FollowCallerLanguageIn(BaseModel):
    follow_caller_language: bool


@router.put("/orgs/{organization_id}/call-settings/follow-caller-language")
async def put_follow_caller_language(
    organization_id: UUID,
    body: FollowCallerLanguageIn,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Save whether the workspace's calls without an agent answer in the
    caller's language when they speak another one. A call's own value and
    an agent's setting still win."""
    values = {"follow_caller_language": body.follow_caller_language}
    await save_call_settings(db, organization_id, values)
    return values
