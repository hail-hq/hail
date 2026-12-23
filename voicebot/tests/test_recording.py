"""Recording capacity and billing must never control the live call."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.models import Call, UsageEvent
from hailhq.core.recordings import (
    apply_egress_info,
    delete_recording,
    recording_enabled,
    recording_state,
)
from hailhq.voicebot import recording as recording_module
from hailhq.voicebot.agent import on_call_end
from hailhq.voicebot.recording import (
    is_recorded,
    start_recording,
    stop_recording,
    will_record,
)
from livekit import api
from sqlalchemy import select

from .test_agent import _make_call_row


@pytest.mark.parametrize(
    "workspace,override,expected",
    [
        (None, None, True),
        (None, True, True),
        (None, False, False),
        (False, None, False),
        (False, True, True),
        (False, False, False),
        (True, None, True),
        (True, False, False),
        (True, True, True),
    ],
)
def test_recording_permission(workspace, override, expected):
    assert recording_enabled(workspace, override) is expected


async def test_exhausted_capacity_keeps_call_and_base_charge(
    async_session, monkeypatch
):
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    call.answered_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    await async_session.commit()
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(
                side_effect=RuntimeError("quota exhausted")
            )
        )
    )
    await start_recording(call_id, f"hail-{call_id}", lk)
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == "unavailable"
    assert call.status == "dialing"
    await asyncio.gather(
        on_call_end(call_id, f"hail-{call_id}"),
        on_call_end(call_id, f"hail-{call_id}"),
    )
    rows = (await async_session.scalars(select(UsageEvent))).all()
    assert len(rows) == 1
    assert rows[0].ref == str(call_id)
    assert rows[0].units >= 30_000
    assert lk.egress.start_room_composite_egress.await_count == 1


@pytest.mark.parametrize(
    "statuses",
    [
        [api.EGRESS_STARTING],
        [api.EGRESS_ACTIVE],
        [api.EGRESS_ACTIVE, api.EGRESS_ENDING],
        [api.EGRESS_ACTIVE, api.EGRESS_FAILED],
        [api.EGRESS_COMPLETE],
    ],
)
async def test_recording_never_changes_the_call_charge(
    async_session, monkeypatch, statuses
):
    """Recording is included in the call price: whatever Egress reports,
    before or after call end, the call has one usage row on its bare id."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.answered_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    await async_session.commit()
    updates = [
        api.EgressInfo(
            egress_id="egress-1",
            room_name=call.livekit_room,
            status=status,
            started_at=1_800_000_000_000_000_000,
            file_results=(
                [api.FileInfo(size=12000, duration=30_000_000_000)]
                if status == api.EGRESS_COMPLETE
                else []
            ),
        )
        for status in statuses
    ]
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(return_value=updates[0])
        )
    )
    await start_recording(call_id, call.livekit_room, lk)
    await async_session.refresh(call)

    # Real order: the call ends first, Egress reports after.
    await on_call_end(call_id, call.livekit_room)
    for info in updates[1:]:
        await apply_egress_info(async_session, call, info)
    await async_session.commit()

    row = (await async_session.scalars(select(UsageEvent))).one()
    assert row.ref == str(call_id)
    assert row.units >= 30_000


@pytest.mark.parametrize(
    "current_status,stale_status,expected_status",
    [
        (api.EGRESS_FAILED, api.EGRESS_ACTIVE, "failed"),
        (api.EGRESS_FAILED, api.EGRESS_COMPLETE, "failed"),
        (api.EGRESS_ACTIVE, api.EGRESS_STARTING, "recording"),
        (api.EGRESS_ENDING, api.EGRESS_ACTIVE, "processing"),
    ],
)
async def test_stale_egress_update_keeps_recording_status(
    async_session,
    session_factory,
    current_status,
    stale_status,
    expected_status,
):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "starting",
        "recording_egress_id": "egress-1",
        "recording_object_key": "recordings/org/call/audio.ogg",
    }
    await async_session.commit()

    async with session_factory() as webhook:
        current_call = await webhook.get(Call, call_id)
        await apply_egress_info(
            webhook,
            current_call,
            api.EgressInfo(
                egress_id="egress-1",
                room_name=call.livekit_room,
                status=current_status,
            ),
        )
        await webhook.commit()
    # Playback reconciliation can still hold a snapshot from before the webhook.
    await apply_egress_info(
        async_session,
        call,
        api.EgressInfo(
            egress_id="egress-1",
            room_name=call.livekit_room,
            status=stale_status,
            file_results=[api.FileInfo(size=12000, duration=30_000_000_000)],
        ),
    )
    await async_session.commit()

    await async_session.refresh(call)
    assert call.recording_status == expected_status
    assert call.recording_s3_key is None


async def test_upload_after_erasure_deletes_object_from_stale_snapshot(
    async_session, session_factory, monkeypatch
):
    """The caller's row predates the erasure: the finished upload is still
    deleted, not left in the bucket."""
    storage = Mock()
    monkeypatch.setattr("hailhq.core.recordings.recording_storage", lambda: storage)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "recording",
        "recording_egress_id": "egress-1",
        "recording_object_key": "recordings/org/call/audio.ogg",
    }
    await async_session.commit()

    async with session_factory() as eraser:
        await delete_recording(await eraser.get(Call, call_id))
        await eraser.commit()
    assert storage.delete_object.call_count == 1

    await apply_egress_info(
        async_session,
        call,
        api.EgressInfo(
            egress_id="egress-1",
            room_name=call.livekit_room,
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(size=12000, duration=30_000_000_000)],
        ),
    )
    await async_session.commit()

    assert storage.delete_object.call_count == 2
    await async_session.refresh(call)
    assert call.recording_status == "erased"
    assert call.recording_s3_key is None


async def test_erasure_from_stale_copy_keeps_egress_id(
    async_session, session_factory, monkeypatch
):
    """The eraser loaded the call before LiveKit's Egress id was saved. The
    erasure keeps that id, so the late upload is still found and deleted."""
    storage = Mock()
    monkeypatch.setattr("hailhq.core.recordings.recording_storage", lambda: storage)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "starting",
        "recording_object_key": "recordings/org/call/audio.ogg",
    }
    await async_session.commit()

    async with session_factory() as eraser:
        stale = await eraser.get(Call, call_id)
        async with session_factory() as starter:
            await recording_state(
                starter,
                call_id,
                recording_egress_id="egress-1",
                recording_status="recording",
            )
            await starter.commit()
        await delete_recording(stale)
        await eraser.commit()

    await async_session.refresh(call)
    assert call.metadata_["recording_egress_id"] == "egress-1"
    assert call.recording_status == "erased"
    await apply_egress_info(
        async_session,
        call,
        api.EgressInfo(
            egress_id="egress-1",
            room_name=call.livekit_room,
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(size=12000, duration=30_000_000_000)],
        ),
    )
    await async_session.commit()
    assert storage.delete_object.call_count == 2


async def test_late_start_after_give_up_stops_egress(async_session, monkeypatch):
    """The call ended while LiveKit was still starting the Egress, and the stop
    path gave up. The late start keeps "unavailable" and stops that Egress."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "recordings-test")
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-late", room_name=call.livekit_room, status=api.EGRESS_STARTING
    )

    async def slow_start(request):
        await stop_recording(call_id, lk, call.livekit_room)
        return info

    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(side_effect=slow_start),
            list_egress=AsyncMock(return_value=SimpleNamespace(items=[])),
            stop_egress=AsyncMock(return_value=info),
        )
    )
    await start_recording(call_id, call.livekit_room, lk)

    await async_session.refresh(call)
    assert call.recording_status == "unavailable"
    lk.egress.stop_egress.assert_awaited_once()
    assert lk.egress.stop_egress.await_args.args[0].egress_id == "egress-late"


@pytest.mark.parametrize(
    "egress_status,expected",
    [
        (api.EGRESS_STARTING, "starting"),
        (api.EGRESS_ACTIVE, "recording"),
        (api.EGRESS_FAILED, "failed"),
    ],
)
async def test_started_egress_keeps_recording(
    async_session, monkeypatch, caplog, egress_status, expected
):
    """LiveKit starts the Egress. The call keeps its Egress id and a live
    status, and nothing stops the Egress."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "recordings-test")
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-ok", room_name=call.livekit_room, status=egress_status
    )
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(return_value=info),
            stop_egress=AsyncMock(),
        )
    )

    await start_recording(call_id, call.livekit_room, lk)

    await async_session.refresh(call)
    assert call.recording_status == expected
    assert call.metadata_["recording_egress_id"] == "egress-ok"
    lk.egress.stop_egress.assert_not_awaited()
    assert "recording start failed" not in caplog.text


@pytest.mark.parametrize("given_up", [False, True])
async def test_failed_save_after_start_keeps_the_egress_id(
    async_session, monkeypatch, given_up
):
    """LiveKit started the Egress, then saving its state failed. The call keeps
    the Egress id, so the end event links the upload instead of deleting it.
    If the stop path already gave up, the start stops that Egress itself."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "recordings-test")
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-kept", room_name=call.livekit_room, status=api.EGRESS_ACTIVE
    )

    async def slow_start(request):
        if given_up:
            # The stop path gives up while LiveKit is still starting.
            async with session_scope() as other:
                await recording_state(other, call_id, recording_status="unavailable")
                await other.commit()
        return info

    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(side_effect=slow_start),
            stop_egress=AsyncMock(),
        )
    )

    async def failing_apply(db, row, egress):
        raise RuntimeError("database blip")

    monkeypatch.setattr("hailhq.voicebot.recording.apply_egress_info", failing_apply)

    await start_recording(call_id, call.livekit_room, lk)

    await async_session.refresh(call)
    assert call.metadata_["recording_egress_id"] == "egress-kept"
    if given_up:
        assert call.recording_status == "unavailable"
        lk.egress.stop_egress.assert_awaited_once()
    else:
        assert call.recording_status == "starting"
        lk.egress.stop_egress.assert_not_awaited()


async def test_stop_keeps_an_egress_saved_during_its_lookup(async_session):
    """The stop path looks the Egress up by room before LiveKit lists it, and
    the start saves its id meanwhile. The stop stops that Egress and never
    marks the recording unavailable, which would delete its upload."""
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {"recording_enabled": True, "recording_status": "starting"}
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-race", room_name=call.livekit_room, status=api.EGRESS_ACTIVE
    )

    async def lookup_while_start_saves(request):
        async with session_scope() as db:
            await recording_state(db, call_id, recording_egress_id="egress-race")
            await db.commit()
        return SimpleNamespace(items=[])

    lk = SimpleNamespace(
        egress=SimpleNamespace(
            list_egress=AsyncMock(side_effect=lookup_while_start_saves),
            stop_egress=AsyncMock(return_value=info),
        )
    )
    await stop_recording(call_id, lk, call.livekit_room)

    await async_session.refresh(call)
    assert call.recording_status != "unavailable"
    lk.egress.stop_egress.assert_awaited_once()
    assert lk.egress.stop_egress.await_args.args[0].egress_id == "egress-race"


@pytest.mark.parametrize("status", ["unavailable", "erased"])
async def test_stop_finds_the_egress_of_a_timed_out_start(async_session, status):
    """The start timed out, so the row has no Egress id (and may have been
    erased since), but LiveKit started the Egress anyway. The stop finds it
    by room, stops it and saves its id, so its upload is matched and deleted
    when it ends."""
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": status,
        "recording_object_key": "recordings/org/call/audio.ogg",
    }
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-orphan", room_name=call.livekit_room, status=api.EGRESS_ACTIVE
    )
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            list_egress=AsyncMock(return_value=SimpleNamespace(items=[info])),
            stop_egress=AsyncMock(return_value=info),
        )
    )
    await stop_recording(call_id, lk, call.livekit_room)

    await async_session.refresh(call)
    assert call.recording_status == status
    assert call.metadata_["recording_egress_id"] == "egress-orphan"
    lk.egress.stop_egress.assert_awaited_once()
    assert lk.egress.stop_egress.await_args.args[0].egress_id == "egress-orphan"


async def test_erasure_during_a_slow_start_stops_the_egress(async_session, monkeypatch):
    """A deletion request came in while LiveKit was starting the Egress. The
    start stops it at once instead of recording until the room closes."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "recordings-test")
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-erased",
        room_name=call.livekit_room,
        status=api.EGRESS_STARTING,
    )

    async def slow_start(request):
        async with session_scope() as db:
            await recording_state(db, call_id, recording_status="erased")
            await db.commit()
        return info

    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(side_effect=slow_start),
            stop_egress=AsyncMock(return_value=info),
        )
    )
    await start_recording(call_id, call.livekit_room, lk)

    await async_session.refresh(call)
    assert call.recording_status == "erased"
    lk.egress.stop_egress.assert_awaited_once()
    assert lk.egress.stop_egress.await_args.args[0].egress_id == "egress-erased"


async def test_upload_of_unavailable_recording_is_deleted(async_session, monkeypatch):
    """The late Egress stopped after the call gave up still uploads what it
    captured. That object is deleted and the call keeps no recording."""
    storage = Mock()
    monkeypatch.setattr("hailhq.core.recordings.recording_storage", lambda: storage)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "unavailable",
        "recording_egress_id": "egress-late",
        "recording_object_key": "recordings/org/call/audio.ogg",
    }
    await async_session.commit()
    await apply_egress_info(
        async_session,
        call,
        api.EgressInfo(
            egress_id="egress-late",
            room_name=call.livekit_room,
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(size=12000, duration=3_000_000_000)],
        ),
    )
    await async_session.commit()
    await async_session.refresh(call)
    storage.delete_object.assert_called_once()
    assert storage.delete_object.call_args.kwargs["Key"] == (
        "recordings/org/call/audio.ogg"
    )
    assert call.recording_status == "unavailable"
    assert call.recording_s3_key is None


async def test_copy_without_egress_id_still_deletes_late_upload(
    async_session, session_factory, monkeypatch
):
    """The caller's copy was loaded before the Egress id was saved. The
    update still matches the current row and deletes the erased upload."""
    storage = Mock()
    monkeypatch.setattr("hailhq.core.recordings.recording_storage", lambda: storage)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "starting",
        "recording_object_key": "recordings/org/call/audio.ogg",
    }
    await async_session.commit()
    async with session_factory() as other:
        await recording_state(
            other, call_id, recording_egress_id="egress-1", recording_status="erased"
        )
        await other.commit()
    await apply_egress_info(
        async_session,
        call,
        api.EgressInfo(
            egress_id="egress-1",
            room_name=call.livekit_room,
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(size=12000, duration=3_000_000_000)],
        ),
    )
    await async_session.commit()
    storage.delete_object.assert_called_once()


async def test_disabled_workspace_never_starts_egress(async_session, monkeypatch):
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    call_id = await _make_call_row(async_session)
    lk = SimpleNamespace(
        egress=SimpleNamespace(start_room_composite_egress=AsyncMock())
    )
    await start_recording(call_id, f"hail-{call_id}", lk)
    lk.egress.start_room_composite_egress.assert_not_awaited()


async def test_completed_recording_does_not_replace_call_status(async_session):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_egress_id": "egress-1",
        "recording_object_key": "recordings/org/call/audio.ogg",
        "recording_status": "processing",
    }
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-1",
        room_name=call.livekit_room,
        status=api.EGRESS_COMPLETE,
        file_results=[
            api.FileInfo(
                filename="untrusted-path",
                size=12000,
                duration=30_000_000_000,
                started_at=1_800_000_000_000_000_000,
            )
        ],
    )
    await apply_egress_info(async_session, call, info)
    await async_session.commit()
    await async_session.refresh(call)
    assert call.recording_s3_key == "recordings/org/call/audio.ogg"
    assert call.recording_duration_ms == 30_000
    assert call.recording_status == "ready"
    assert call.status == "dialing"


async def test_late_upload_cannot_restore_erased_recording(async_session, monkeypatch):
    storage = Mock()
    monkeypatch.setattr("hailhq.core.recordings.recording_storage", lambda: storage)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_egress_id": "egress-erased",
        "recording_object_key": "recordings/org/call/audio.ogg",
        "recording_status": "processing",
    }
    await async_session.commit()
    await delete_recording(call)
    await async_session.commit()
    await recording_state(async_session, call_id, recording_status="recording")
    await async_session.commit()
    await async_session.refresh(call)
    assert call.recording_status == "erased"
    await apply_egress_info(
        async_session,
        call,
        api.EgressInfo(
            egress_id="egress-erased",
            room_name=call.livekit_room,
            status=api.EGRESS_COMPLETE,
            file_results=[api.FileInfo(size=1200, duration=1_000_000_000)],
        ),
    )
    await async_session.commit()
    await async_session.refresh(call)
    assert call.recording_s3_key is None
    assert call.recording_status == "erased"
    assert storage.delete_object.call_count == 2


@pytest.mark.parametrize("days", [7, 30, 365])
async def test_recording_uses_snapshotted_storage_expiry(
    async_session, monkeypatch, days
):
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "hail_recording_retention_days", 365)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "requested",
        "recording_retention_days": days,
    }
    await async_session.commit()
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            start_room_composite_egress=AsyncMock(
                return_value=api.EgressInfo(
                    egress_id="egress-retention",
                    room_name=call.livekit_room,
                    status=api.EGRESS_ACTIVE,
                )
            )
        )
    )
    await start_recording(call_id, call.livekit_room, lk)
    request = lk.egress.start_room_composite_egress.await_args.args[0]
    assert request.file_outputs[0].filepath.startswith(f"recordings/{days}d/")


async def test_cancelled_start_never_leaves_recording_starting(async_session):
    """A start that died before LiveKit answered has no Egress id to reconcile,
    so the stop path settles the status instead of leaving it "starting"."""
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "starting",
        "recording_object_key": "recordings/365d/org/call/audio.ogg",
    }
    await async_session.commit()
    lk = SimpleNamespace(egress=SimpleNamespace(stop_egress=AsyncMock()))
    await stop_recording(call_id, lk)
    await async_session.refresh(call)
    assert call.recording_status == "unavailable"
    lk.egress.stop_egress.assert_not_awaited()


async def test_cancelled_start_recovers_egress_by_room(async_session):
    """LiveKit may have started the Egress although our start task was
    cancelled before the id was stored; stop it instead of orphaning it."""
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "starting",
        "recording_object_key": "recordings/365d/org/call/audio.ogg",
    }
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-orphan", room_name=call.livekit_room, status=api.EGRESS_ACTIVE
    )
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            list_egress=AsyncMock(return_value=SimpleNamespace(items=[info])),
            stop_egress=AsyncMock(
                return_value=api.EgressInfo(
                    egress_id="egress-orphan",
                    room_name=call.livekit_room,
                    status=api.EGRESS_ENDING,
                )
            ),
        )
    )
    await stop_recording(call_id, lk, call.livekit_room)
    await async_session.refresh(call)
    assert call.metadata_["recording_egress_id"] == "egress-orphan"
    assert call.recording_status != "unavailable"
    lk.egress.stop_egress.assert_awaited_once()


@pytest.mark.parametrize("status", ["ready", "failed"])
async def test_terminal_recording_needs_no_duplicate_stop(async_session, status):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {"recording_egress_id": "egress-done", "recording_status": status}
    await async_session.commit()
    lk = SimpleNamespace(egress=SimpleNamespace(stop_egress=AsyncMock()))
    await stop_recording(call_id, lk)
    lk.egress.stop_egress.assert_not_awaited()
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == status


@pytest.mark.parametrize("completed", [True, False])
async def test_stop_racing_room_deletion_reconciles_only_terminal_egress(
    async_session, caplog, completed
):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_egress_id": "egress-race",
        "recording_object_key": "recordings/365d/org/call/audio.ogg",
        "recording_status": "recording",
    }
    await async_session.commit()
    info = api.EgressInfo(
        egress_id="egress-race",
        room_name=call.livekit_room,
        status=api.EGRESS_COMPLETE if completed else api.EGRESS_ACTIVE,
        file_results=[api.FileInfo(size=1200, duration=2_000_000_000)],
    )
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            stop_egress=AsyncMock(
                side_effect=api.ServerError(
                    api.ServerErrorCode.FAILED_PRECONDITION,
                    "already finished",
                    status=412,
                )
            ),
            list_egress=AsyncMock(return_value=SimpleNamespace(items=[info])),
        )
    )
    await stop_recording(call_id, lk, call.livekit_room)
    await async_session.refresh(call)
    if completed:
        assert call.recording_status == "ready"
        assert call.recording_duration_ms == 2000
        assert "recording stop deferred" not in caplog.text
    else:
        assert call.recording_status == "recording"
        assert "recording stop deferred" in caplog.text


async def test_permission_failure_is_not_treated_as_already_stopped(
    async_session, caplog
):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {
        "recording_egress_id": "egress-forbidden",
        "recording_status": "recording",
    }
    await async_session.commit()
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            stop_egress=AsyncMock(
                side_effect=api.ServerError(
                    api.ServerErrorCode.PERMISSION_DENIED, "denied", status=403
                )
            ),
            list_egress=AsyncMock(),
        )
    )
    await stop_recording(call_id, lk)
    lk.egress.list_egress.assert_not_awaited()
    assert "recording stop deferred" in caplog.text


async def test_erased_recording_still_stops_active_capture(async_session):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {
        "recording_egress_id": "egress-erased",
        "recording_status": "erased",
    }
    await async_session.commit()
    lk = SimpleNamespace(
        egress=SimpleNamespace(
            stop_egress=AsyncMock(
                return_value=api.EgressInfo(
                    egress_id="egress-erased",
                    room_name=call.livekit_room,
                    status=api.EGRESS_ENDING,
                )
            )
        )
    )
    await stop_recording(call_id, lk)
    lk.egress.stop_egress.assert_awaited_once()
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == "erased"


async def test_flow_recorded_call_starts_with_no_agent(async_session, monkeypatch):
    """A ring-first call that the flow records has no agent: the recording
    starts all the same, and is_recorded tells the people who pick up."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "recordings-test")
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.agent_id = None
    call.livekit_room = f"hail-{call_id}"
    call.metadata_ = {"recording_enabled": True, "recording_status": "requested"}
    await async_session.commit()
    assert await is_recorded(call_id) is True
    info = api.EgressInfo(
        egress_id="egress-1", room_name=call.livekit_room, status=api.EGRESS_ACTIVE
    )
    lk = SimpleNamespace(
        egress=SimpleNamespace(start_room_composite_egress=AsyncMock(return_value=info))
    )
    await start_recording(call_id, call.livekit_room, lk)
    lk.egress.start_room_composite_egress.assert_awaited_once()


async def test_is_recorded_false_when_off(async_session):
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {"recording_enabled": False, "recording_status": "disabled"}
    await async_session.commit()
    assert await is_recorded(call_id) is False


@pytest.mark.parametrize(
    ("enabled", "deploy_records", "bucket", "expected"),
    [
        (True, True, "recordings-test", True),
        (False, True, "recordings-test", False),
        (True, False, "recordings-test", False),
        (True, True, "", False),
    ],
)
async def test_will_record_follows_the_call_and_the_deploy(
    async_session, monkeypatch, enabled, deploy_records, bucket, expected
):
    """The opening says the call is recorded only when the call records and
    this deploy can store the file (as the recording's own start checks)."""
    monkeypatch.setattr(settings, "hail_recording_enabled", deploy_records)
    monkeypatch.setattr(settings, "s3_bucket", bucket)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {"recording_enabled": enabled}
    await async_session.commit()
    assert await will_record(call_id) is expected


async def test_will_record_says_so_when_the_call_cannot_be_read(monkeypatch):
    """A read error counts as recorded: an extra notice, never a recording
    nobody was told about."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "recordings-test")

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(recording_module, "session_scope", broken)
    assert await will_record(uuid.uuid4()) is True
