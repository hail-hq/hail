"""Recording state and signed playback."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

import boto3
from botocore.config import Config
from hailhq.core.config import settings
from hailhq.core.models import Call, OrganizationCallSettings
from livekit import api
from sqlalchemy import ColumnElement, cast, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_object_session

logger = logging.getLogger(__name__)


def recording_enabled(workspace: bool | None, override: bool | None = None) -> bool:
    """A per-call/agent choice wins either way; ``None`` follows the workspace.

    No saved workspace choice (``None``) means the default: recording on.
    """
    if override is not None:
        return override
    return workspace is not False


def recording_call_metadata(
    workspace: OrganizationCallSettings | None,
    *,
    override: bool | None,
) -> dict:
    """Snapshot the recording decision and retention onto a new ``Call``.

    The deploy flag gates every path: a workspace that records on a deploy
    that later turned recording off is not recorded. An explicit
    per-call/agent choice wins; otherwise recording is on unless the
    workspace turned it off, self-hosted deploys included. Old calls keep
    their snapshot when the workspace changes.
    """
    saved = workspace.recording_enabled if workspace else None
    record = settings.hail_recording_enabled and recording_enabled(saved, override)
    return {
        # A workspace with no saved settings gets the server's period. A
        # saved row holds its own: days, or None, kept while the account is
        # open.
        "recording_retention_days": (
            workspace.recording_retention_days
            if workspace
            else settings.hail_recording_retention_days
        ),
        "recording_enabled": record,
        "recording_status": "requested" if record else "disabled",
    }


def recording_retention_days(call: Call) -> int | None:
    """Use the call snapshot; changing workspace settings never changes old
    audio. None: kept while the account is open. A call with no snapshot
    keeps its audio for a year."""
    meta = call.metadata_ or {}
    days = meta.get("recording_retention_days")
    if days is None and "recording_retention_days" in meta:
        return None
    return days if type(days) is int and days in (7, 30, 365) else 365


def recording_object_key(call: Call) -> str:
    """Where the call's audio is stored. The folder decides when object
    storage expires it (``infra/terraform/s3_assets.tf``): one per period
    under ``recordings/``, and ``recordings-kept/``, which no expiry rule
    reaches, for a recording kept while the account is open. Playback,
    erasing the call or the person's data, and closing the account all use
    the key stored on the call, whatever its folder."""
    days = recording_retention_days(call)
    folder = "recordings-kept" if days is None else f"recordings/{days}d"
    return f"{folder}/{call.organization_id}/{call.id}/audio.ogg"


_storage = None


def recording_storage():
    """One boto3 client per process; it is thread-safe and reusable."""
    global _storage
    if _storage is None:
        _storage = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint or None,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key or None,
            aws_secret_access_key=settings.s3_secret_key or None,
            # Bounded, so a stuck upload at call end cannot hold the job
            # process for minutes (botocore defaults: 60 s each, 5 tries).
            config=Config(
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )
    return _storage


def _recording_transition_allowed(next_status: str) -> ColumnElement[bool]:
    # "unavailable" is final too. No stop runs for an Egress that starts
    # after it, so start_recording stops that Egress itself.
    blocked = ("ready", "failed", "erased", "unavailable")
    if next_status == "starting":
        # A delayed start response can arrive after capture has begun.
        blocked += ("recording", "processing")
    elif next_status == "recording":
        # A delayed ACTIVE can arrive after Egress started ending.
        blocked += ("processing",)
    status = Call.metadata_["recording_status"].astext
    return func.coalesce(status, "").not_in(blocked)


async def recording_state(db: AsyncSession, call_id: UUID, **values) -> None:
    statement = update(Call).where(Call.id == call_id)
    if "recording_status" in values:
        # An Egress response can arrive after another transaction finalized it.
        statement = statement.where(
            _recording_transition_allowed(values["recording_status"])
        )
    await db.execute(
        statement.values(metadata_=Call.metadata_.op("||")(cast(values, JSONB)))
    )


async def link_recording(
    db: AsyncSession, call_id: UUID, key: str, duration_ms: int
) -> None:
    """Point a call at its uploaded file, unless its recording already ended.

    The caller then sets ``recording_status`` to ``ready``.
    """
    await db.execute(
        update(Call)
        .where(Call.id == call_id, _recording_transition_allowed("ready"))
        .values(recording_s3_key=key, recording_duration_ms=duration_ms)
    )


# Egress states after which LiveKit writes no more audio.
EGRESS_TERMINAL = frozenset(
    {
        api.EGRESS_COMPLETE,
        api.EGRESS_LIMIT_REACHED,
        api.EGRESS_FAILED,
        api.EGRESS_ABORTED,
    }
)


async def apply_egress_info(db: AsyncSession, call: Call, info: api.EgressInfo) -> None:
    """Idempotent reconciliation. Never use a vendor-supplied object key."""
    # The caller's row can be older than the Egress id, an erasure or a
    # webhook that finished the recording, so reload it under a row lock
    # before any check. delete_recording then writes back current metadata,
    # never an old copy. The lock is held through one S3 delete at most.
    await db.refresh(call, with_for_update=True)
    meta = call.metadata_ or {}
    if (
        meta.get("recording_egress_id") != info.egress_id
        or info.room_name != call.livekit_room
    ):
        return
    status = meta.get("recording_status")
    if status == "erased":
        # Uploads can finish after a deletion request. Remove that object too.
        if info.status in EGRESS_TERMINAL:
            await delete_recording(call)
        return
    if status == "unavailable":
        # A late Egress was stopped after the call gave up on recording.
        # Its partial upload is not kept: the call has no recording.
        key = meta.get("recording_object_key")
        if info.status in EGRESS_TERMINAL and key:
            await _delete_object(key)
        return
    if status in {"ready", "failed"}:
        return
    file = info.file_results[0] if info.file_results else None
    started = (file.started_at if file and file.started_at else info.started_at) / 1e9
    values = {"recording_status": "processing"}
    if started > 0:
        values["recording_started_at"] = started
    if info.status == api.EGRESS_STARTING:
        values["recording_status"] = "starting"
    elif info.status == api.EGRESS_ACTIVE:
        values["recording_status"] = "recording"
    elif info.status in {api.EGRESS_COMPLETE, api.EGRESS_LIMIT_REACHED}:
        if (
            file
            and file.size > 0
            and file.duration > 0
            and meta.get("recording_object_key")
        ):
            await link_recording(
                db,
                call.id,
                meta["recording_object_key"],
                file.duration // 1_000_000,
            )
            values["recording_status"] = "ready"
            values["recording_partial"] = info.status == api.EGRESS_LIMIT_REACHED
        else:
            values["recording_status"] = "failed"
    elif info.status in {api.EGRESS_FAILED, api.EGRESS_ABORTED}:
        values["recording_status"] = "failed"
    await recording_state(db, call.id, **values)
    # The UPDATEs on this path expire the call's columns. Reload them, so a
    # caller that reads them next does no lazy IO in its async session. The
    # early returns above run no UPDATE; one that adds an UPDATE must reload.
    await db.refresh(call)


async def presign_recording(call: Call) -> str | None:
    if (
        not call.recording_s3_key
        or (call.metadata_ or {}).get("recording_status") == "erased"
    ):
        return None
    expires_in = 900
    days = recording_retention_days(call)
    if call.ended_at and days is not None:
        remaining = (
            days * 86400 - (datetime.now(timezone.utc) - call.ended_at).total_seconds()
        )
        if remaining <= 0:
            return None
        expires_in = min(expires_in, max(1, int(remaining)))
    return await asyncio.to_thread(
        recording_storage().generate_presigned_url,
        "get_object",
        Params={"Bucket": settings.s3_bucket, "Key": call.recording_s3_key},
        ExpiresIn=expires_in,
    )


async def _delete_object(key: str) -> None:
    await asyncio.to_thread(
        recording_storage().delete_object, Bucket=settings.s3_bucket, Key=key
    )


async def delete_recording(call: Call) -> None:
    """Delete the object before clearing its reference. S3 delete is idempotent.

    Reloads the call under a row lock first. A caller's copy can predate an
    Egress update, and writing it back would drop the Egress id that lets a
    late upload be found and deleted. The reload drops unsaved changes to
    ``call``, so change it only after this returns. Bulk callers should visit
    calls in a fixed order (by id) so two runs never lock rows crosswise."""
    session = async_object_session(call)
    if session is not None:
        await session.refresh(call, with_for_update=True)
    key = call.recording_s3_key or (call.metadata_ or {}).get("recording_object_key")
    if key:
        await _delete_object(key)
    call.recording_s3_key = None
    call.recording_duration_ms = None
    # The who-spoke-when timeline and the waveform describe the audio: they
    # go with it.
    meta = {
        k: v
        for k, v in (call.metadata_ or {}).items()
        if k not in {"recording_speakers", "recording_waveform"}
    }
    call.metadata_ = {**meta, "recording_status": "erased"}


# A recording made in the voicebot finishes at most a minute or two after its
# call ends. Past this, its job process died mid-call or mid-upload.
STALE_RECORDING_SECONDS = 15 * 60


async def sweep_stale_recordings(db: AsyncSession) -> list[UUID]:
    """Mark recordings the voicebot never finished as ``failed``.

    Only voicebot recordings (no Egress id): LiveKit Egress reports its own
    end. Deletes any object an upload left behind, so a failed recording
    keeps no audio. Rows another transaction holds are skipped.
    """
    calls = (
        (
            await db.execute(
                select(Call)
                .where(
                    Call.metadata_["recording_status"].astext.in_(
                        ("recording", "processing")
                    ),
                    Call.metadata_["recording_egress_id"].astext.is_(None),
                    Call.ended_at.is_not(None),
                    Call.ended_at
                    < func.now() - timedelta(seconds=STALE_RECORDING_SECONDS),
                )
                .order_by(Call.id)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    failed = []
    storage_down = False
    for call in calls:
        key = (call.metadata_ or {}).get("recording_object_key")
        if key and storage_down:
            continue  # Each try waits out the client's retries: one per sweep.
        try:
            if key:
                await _delete_object(key)
        except Exception:
            # Storage down: keep the status, so the next sweep retries.
            logger.warning(
                "stale recording object not deleted for call_id=%s",
                call.id,
                exc_info=True,
            )
            storage_down = True
            continue
        await recording_state(db, call.id, recording_status="failed")
        failed.append(call.id)
    return failed
