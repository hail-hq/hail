"""Best-effort LiveKit audio-only recording. Failures never own the call."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.models import Call
from hailhq.core.recordings import (
    EGRESS_TERMINAL,
    apply_egress_info,
    recording_retention_days,
    recording_state,
)
from livekit import api

logger = logging.getLogger(__name__)


async def is_recorded(call_id: UUID) -> bool:
    """True when this call is set to be recorded (a person who picks up a
    forward or handover ring is told). False on any read error."""
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id)
            return bool(call and (call.metadata_ or {}).get("recording_enabled"))
    except Exception:
        logger.exception("call_id=%s recording state unreadable", call_id)
        return False


async def start_recording(call_id: UUID, room_name: str, lkapi) -> None:
    """One Egress per call. Never retry a full quota or ambiguous start."""
    info: api.EgressInfo | None = None
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id, with_for_update=True)
            if call is None or not (call.metadata_ or {}).get("recording_enabled"):
                return
            if (call.metadata_ or {}).get("recording_status") != "requested":
                return
            if not settings.hail_recording_enabled or not settings.s3_bucket:
                await recording_state(db, call_id, recording_status="unavailable")
                await db.commit()
                return
            days = recording_retention_days(call)
            key = f"recordings/{days}d/{call.organization_id}/{call_id}/audio.ogg"
            await recording_state(
                db, call_id, recording_status="starting", recording_object_key=key
            )
            await db.commit()
        request = api.RoomCompositeEgressRequest(
            room_name=room_name,
            audio_only=True,
            audio_mixing=api.DUAL_CHANNEL_AGENT,
            advanced=api.EncodingOptions(
                audio_codec=api.OPUS, audio_bitrate=48, audio_frequency=48000
            ),
            file_outputs=[
                api.EncodedFileOutput(
                    file_type=api.OGG,
                    filepath=key,
                    # No sidecar manifest: erasure deletes exactly one object.
                    disable_manifest=True,
                    s3=api.S3Upload(
                        bucket=settings.s3_bucket,
                        region=settings.s3_region,
                        endpoint=settings.s3_endpoint,
                        access_key=settings.s3_access_key,
                        secret=settings.s3_secret_key,
                        force_path_style=bool(settings.s3_endpoint),
                    ),
                )
            ],
        )
        info = await asyncio.wait_for(
            lkapi.egress.start_room_composite_egress(request), timeout=5
        )
        async with session_scope() as db:
            await recording_state(db, call_id, recording_egress_id=info.egress_id)
            call = await db.get(Call, call_id, populate_existing=True)
            if call:
                await apply_egress_info(db, call, info)
            # "erased": a deletion request came in while LiveKit was starting.
            given_up = call is not None and (call.metadata_ or {}).get(
                "recording_status"
            ) in {"unavailable", "erased"}
            await db.commit()
        if given_up:
            # The stop path gave up before LiveKit answered, so nothing else
            # stops this Egress.
            await _stop_late_egress(lkapi, call_id, info.egress_id)
    except Exception:
        logger.warning(
            "recording start failed for call_id=%s egress_id=%s; continuing call",
            call_id,
            info.egress_id if info else None,
            exc_info=True,
        )
        stop_late = False
        try:
            async with session_scope() as db:
                if info is not None:
                    # LiveKit is already recording. Keep its Egress id so the
                    # stop path and the Egress events link the upload; marking
                    # it unavailable would delete the audio when it ends.
                    # Lock the row: the stop path may have given up meanwhile.
                    call = await db.get(
                        Call, call_id, with_for_update=True, populate_existing=True
                    )
                    # Read before the UPDATE, which expires the row.
                    stop_late = call is not None and (call.metadata_ or {}).get(
                        "recording_status"
                    ) in {"unavailable", "erased"}
                    await recording_state(
                        db, call_id, recording_egress_id=info.egress_id
                    )
                else:
                    await recording_state(db, call_id, recording_status="unavailable")
                await db.commit()
        except Exception:
            logger.warning(
                "recording state write failed for call_id=%s", call_id, exc_info=True
            )
        if stop_late:
            # Nothing else stops this Egress: the stop path already gave up.
            await _stop_late_egress(lkapi, call_id, info.egress_id)


async def _stop_late_egress(lkapi, call_id: UUID, egress_id: str) -> None:
    """Stop an Egress that LiveKit started after the stop path gave up."""
    try:
        await asyncio.wait_for(
            lkapi.egress.stop_egress(api.StopEgressRequest(egress_id=egress_id)),
            timeout=5,
        )
    except Exception:
        logger.warning(
            "late Egress stop failed for call_id=%s egress_id=%s; "
            "it runs until the room closes",
            call_id,
            egress_id,
            exc_info=True,
        )


async def _active_egress_id(room_name: str | None, lkapi) -> str | None:
    """An Egress LiveKit started although our start task was cancelled first."""
    if not room_name:
        return None
    result = await asyncio.wait_for(
        lkapi.egress.list_egress(
            api.ListEgressRequest(room_name=room_name, active=True)
        ),
        timeout=3,
    )
    for info in result.items:
        return info.egress_id
    return None


async def stop_recording(call_id: UUID, lkapi, room_name: str | None = None) -> None:
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id)
            meta = (call.metadata_ or {}) if call else {}
            if meta.get("recording_status") in {"ready", "failed"}:
                return
            egress_id = meta.get("recording_egress_id")
            status = meta.get("recording_status")
            if not egress_id and (
                status == "starting"
                or (
                    status in {"unavailable", "erased"}
                    and meta.get("recording_object_key")
                )
            ):
                # The start was cancelled, or timed out, before LiveKit
                # answered. LiveKit may still have started the Egress, so
                # look it up by room and stop it; never leave the row
                # "starting". An "unavailable" or "erased" row keeps its
                # status, and the Egress's upload is deleted when it ends.
                egress_id = await _active_egress_id(room_name, lkapi)
                if egress_id:
                    await recording_state(db, call_id, recording_egress_id=egress_id)
                else:
                    # The start can save its Egress id while the lookup runs
                    # (LiveKit lists an Egress a moment after it starts).
                    # Re-read under a row lock: stop that Egress rather than
                    # mark it unavailable, which deletes its upload.
                    await db.refresh(call, with_for_update=True)
                    egress_id = (call.metadata_ or {}).get("recording_egress_id")
                    if not egress_id:
                        await recording_state(
                            db, call_id, recording_status="unavailable"
                        )
                await db.commit()
        if not egress_id:
            return
        try:
            info = await asyncio.wait_for(
                lkapi.egress.stop_egress(api.StopEgressRequest(egress_id=egress_id)),
                timeout=5,
            )
        except api.ServerError as exc:
            if exc.code != api.ServerErrorCode.FAILED_PRECONDITION:
                raise
            # Room deletion may have completed Egress before this stop request.
            # Reconcile its terminal result; don't hide unrelated stop failures.
            # https://docs.livekit.io/reference/other/egress/api/
            result = await asyncio.wait_for(
                lkapi.egress.list_egress(api.ListEgressRequest(egress_id=egress_id)),
                timeout=3,
            )
            info = next(
                (
                    item
                    for item in result.items
                    if item.egress_id == egress_id and item.status in EGRESS_TERMINAL
                ),
                None,
            )
            if info is None:
                raise
        async with session_scope() as db:
            call = await db.get(Call, call_id)
            if call:
                await apply_egress_info(db, call, info)
            await db.commit()
    except Exception:
        logger.warning("recording stop deferred for call_id=%s", call_id, exc_info=True)
