"""The in-process call recorder: one stereo Ogg/Opus file, uploaded at call end.

These tests run real LiveKit audio tracks (local tracks need no server) and
decode the real file, so they cover the mix, the timeline and the encoder.
Storage is a fake S3 client.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import os
import queue
import statistics
import threading
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import av
import numpy as np
import pytest
from hailhq.core import recordings as core_recordings
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.models import Call
from hailhq.core.recordings import delete_recording
from hailhq.voicebot import agent, recording
from hailhq.voicebot.recording import CallRecorder
from livekit import rtc

from .test_agent import _make_call_row

ORG_ID = UUID("11111111-2222-3333-4444-555555555555")


class FakeStorage:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def upload_fileobj(self, file, bucket, key, ExtraArgs=None):
        if self.fail:
            raise RuntimeError("storage down")
        assert bucket == settings.s3_bucket
        assert ExtraArgs == {"ContentType": "audio/ogg"}
        self.objects[key] = file.read()

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.objects.pop(Key, None)


class FakeRoom(rtc.EventEmitter):
    """Room with real tracks: the agent's own, and remote ones."""

    def __init__(self) -> None:
        super().__init__()
        self.local_participant = SimpleNamespace(track_publications={})
        self.remote_participants: dict[str, SimpleNamespace] = {}


class Source:
    """A real LiveKit audio track fed by hand."""

    def __init__(self, name: str, sample_rate: int = 48_000) -> None:
        self.rate = sample_rate
        self.source = rtc.AudioSource(sample_rate, 1, queue_size_ms=1000)
        self.track = rtc.LocalAudioTrack.create_audio_track(name, self.source)
        self.track._info.sid = f"TR_{name}"
        self.pub = SimpleNamespace(track=self.track)
        self._t = 0

    async def play(self, seconds: float, hz: float | None) -> None:
        """Real-time audio: a tone, or silence when ``hz`` is None."""
        n = self.rate // 100
        for _ in range(int(seconds * 100)):
            t = (np.arange(n) + self._t) / self.rate
            self._t += n
            data = np.zeros(n) if hz is None else np.sin(2 * np.pi * hz * t) * 8000
            frame = rtc.AudioFrame(data.astype(np.int16).tobytes(), self.rate, 1, n)
            await self.source.capture_frame(frame)
        await self.source.wait_for_playout()


def _decode(data: bytes, path) -> np.ndarray:
    """The file as a (2, samples) array at 48 kHz: left = agent, right = others."""
    path.write_bytes(data)
    with av.open(str(path)) as container:
        assert container.streams.audio[0].channels == 2
        frames = [f.to_ndarray() for f in container.decode(audio=0)]
    return np.concatenate(frames, axis=1).astype(np.float32)


def _level(channel: np.ndarray, start: float, end: float, hz: float) -> float:
    """Strength of one tone in a window of one decoded channel (48 kHz)."""
    window = channel[int(start * 48_000) : int(end * 48_000)]
    t = np.arange(window.size) / 48_000
    return float(
        abs(np.dot(window, np.exp(-2j * np.pi * hz * t))) / max(window.size, 1)
    )


def _heard(channel: np.ndarray, hz: float) -> list[float]:
    """Starts (s) of the 100 ms windows where the tone is clearly present."""
    return [
        i / 10
        for i in range(int(channel.size / 4800))
        if _level(channel, i / 10, i / 10 + 0.1, hz) > 0.05
    ]


def _strongest(channel: np.ndarray, hz: float) -> tuple[float, float]:
    """The tone's strongest 100 ms window in the whole channel: its level
    and its start (s). Windows overlap by half, so a short tone that
    straddles two blocks still fills most of one window."""
    return max(
        (_level(channel, i / 20, i / 20 + 0.1, hz), i / 20)
        for i in range(max(int(channel.size / 2400) - 1, 1))
    )


@pytest.fixture
def storage(monkeypatch) -> FakeStorage:
    fake = FakeStorage()
    monkeypatch.setattr(recording, "recording_storage", lambda: fake)
    monkeypatch.setattr(core_recordings, "recording_storage", lambda: fake)
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "s3_bucket", "hail-test-recordings")
    return fake


@pytest.fixture(autouse=True)
def spool(monkeypatch, tmp_path):
    """Each test gets its own spool folder and an idle host."""
    folder = tmp_path / "spool"
    monkeypatch.setattr(recording, "SPOOL_DIR", str(folder))
    monkeypatch.setattr(recording.os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    return folder


async def _requested_call(async_session, days: int | None = 30) -> UUID:
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {
        "recording_enabled": True,
        "recording_status": "requested",
        "recording_retention_days": days,
    }
    await async_session.commit()
    return call_id


async def _call(async_session, call_id: UUID) -> Call:
    return await async_session.get(Call, call_id, populate_existing=True)


def _role(identity: str) -> str:
    return "handover_contact" if identity.startswith("human-") else "caller"


async def test_file_holds_everyone_on_their_side(async_session, storage, tmp_path):
    """Agent on the left, caller and handover contact on the right, each at
    the time they spoke, and who spoke when. The agent's speech after the
    pickup mute is not in the file."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    caller, agent, contact = Source("caller"), Source("agent", 24_000), Source("c")
    room.local_participant.track_publications["agent"] = agent.pub
    room.remote_participants["caller"] = SimpleNamespace(
        identity="caller-1", track_publications={"caller": caller.pub}
    )

    rec = await CallRecorder.start(call_id, room, role_of=_role)
    assert rec is not None
    call = await _call(async_session, call_id)
    key = f"recordings/30d/{ORG_ID}/{call_id}/audio.ogg"
    assert call.metadata_["recording_status"] == "recording"
    assert call.metadata_["recording_object_key"] == key

    # 0 to 1 s: the caller; 1 to 2 s: the agent; then the contact picks up.
    await asyncio.gather(caller.play(1.0, 300), agent.play(1.0, None))
    await asyncio.gather(caller.play(1.0, None), agent.play(1.0, 700))
    room.emit(
        "track_subscribed",
        contact.track,
        contact.pub,
        SimpleNamespace(identity="human-1-a"),
    )
    agent.track.mute()  # the handover pickup mutes the agent
    await asyncio.gather(
        caller.play(1.0, None), agent.play(1.0, 700), contact.play(1.0, 1100)
    )
    rec.stop_capture()
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    meta = call.metadata_
    assert meta["recording_status"] == "ready"
    assert meta["recording_partial"] is False
    assert meta["recording_channels"] == "agent,others"
    assert call.recording_s3_key == key
    assert 2_500 <= call.recording_duration_ms <= 4_000
    assert rec._file.closed and not os.path.exists(rec._marker)

    left, right = _decode(storage.objects[key], tmp_path / "call.ogg")
    # Timing on a loaded machine can shift by a few hundred ms, so check who
    # is where, in which order, and that nothing leaks across channels.
    caller_at = _heard(right, 300)
    agent_at = _heard(left, 700)
    contact_at = _heard(right, 1100)
    assert caller_at and agent_at and contact_at
    assert not _heard(left, 300) and not _heard(left, 1100)
    assert not _heard(right, 700)
    assert max(caller_at) < min(agent_at) + 0.2 < min(contact_at)
    # The muted agent: nothing on the left once the contact is on.
    assert max(agent_at) < min(contact_at) + 0.2
    assert 0.6 <= len(agent_at) * 0.1 <= 1.4  # one second, not two

    speakers = {s["speaker"]: s for s in meta["recording_speakers"]}
    assert set(speakers) == {"agent", "caller", "handover_contact"}
    assert speakers["agent"]["channel"] == "left"
    assert speakers["caller"]["channel"] == "right"
    assert speakers["handover_contact"]["channel"] == "right"

    def spoke(name: str) -> int:
        return sum(e - s for s, e in speakers[name]["active_ms"])

    assert 700 <= spoke("caller") <= 1300
    assert 700 <= spoke("agent") <= 1300  # the muted second is not counted
    assert 700 <= spoke("handover_contact") <= 1300
    first = {name: speakers[name]["active_ms"][0][0] for name in speakers}
    assert first["caller"] < first["agent"] < first["handover_contact"]

    # The waveform: one point per 100 ms block, per channel, 0 to 100. The
    # caller is loud on the right first, the agent on the left after.
    left_peaks, right_peaks = meta["recording_waveform"]
    blocks = call.recording_duration_ms // recording.BLOCK_MS
    assert len(left_peaks) == len(right_peaks) == blocks
    assert all(0 <= p <= 100 for p in left_peaks + right_peaks)

    def loud(peaks: list[int]) -> int:
        return next(i for i, p in enumerate(peaks) if p >= 10)

    assert loud(right_peaks) < loud(left_peaks)
    assert max(left_peaks[: loud(right_peaks) + 1]) < 10


async def _recording(async_session) -> tuple[UUID, CallRecorder]:
    """A call recorded from its answer, with half a second of the agent."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    assert rec is not None
    await agent.play(0.5, 440)
    return call_id, rec


async def test_a_call_that_ends_before_the_notice_keeps_no_audio(
    async_session, storage, spool
):
    call_id, rec = await _recording(async_session)
    rec.stop_capture()
    await rec.finish(told=False)
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "erased"
    assert call.metadata_["recording_told"] is False
    assert call.recording_s3_key is None and call.recording_duration_ms is None
    assert "recording_speakers" not in call.metadata_
    assert "recording_waveform" not in call.metadata_
    assert storage.objects == {}
    assert rec._file.closed and list(spool.iterdir()) == []


async def test_a_deleted_recording_cannot_start_or_come_back(async_session, storage):
    call_id, rec = await _recording(async_session)
    await rec.finish(told=False)
    assert await CallRecorder.start(call_id, FakeRoom()) is None
    async with session_scope() as db:
        await core_recordings.link_recording(db, call_id, "late.ogg", 1000)
        await core_recordings.recording_state(db, call_id, recording_status="ready")
        await db.commit()
    call = await _call(async_session, call_id)
    assert call.recording_s3_key is None
    assert call.metadata_["recording_status"] == "erased"


async def test_audio_is_deleted_also_when_the_row_cannot_be_written(
    async_session, storage, spool, monkeypatch
):
    call_id, rec = await _recording(async_session)

    async def down(*_a, **_k):
        raise RuntimeError("database down")

    monkeypatch.setattr(recording, "recording_state", down)
    await rec.finish(told=False)
    assert storage.objects == {}
    assert rec._file.closed and list(spool.iterdir()) == []
    # The stale recording sweep closes the row.
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "recording"


async def test_audio_has_no_name_on_disk_while_the_call_runs(
    async_session, storage, spool
):
    """The job process can die at any moment: the system then deletes an open
    file with no name. Only an empty marker stays behind."""
    _, rec = await _recording(async_session)
    try:
        await asyncio.sleep(1.5)  # The encoder writes a page a second.
        assert os.fstat(rec._file.fileno()).st_nlink == 0
        assert [p.stat().st_size for p in spool.iterdir()] == [0]
    finally:
        await rec.finish(told=False)


async def test_key_presses_are_written_as_tones(async_session, storage, tmp_path):
    """A caller's keypad press on the right, the agent's on the left."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.5, None)
    room.emit("sip_dtmf_received", rtc.SipDTMF(code=5, digit="5", participant=None))
    await agent.play(0.5, None)
    recording.note_dtmf(room, "#")
    await agent.play(0.5, None)
    await rec.finish(told=True)

    key = (await _call(async_session, call_id)).recording_s3_key
    left, right = _decode(storage.objects[key], tmp_path / "keys.ogg")
    # "5" is 770 + 1336 Hz, "#" is 941 + 1477 Hz. A track that stalls makes
    # the file longer than the 1.5 s played (silence keeps call time), so a
    # tone can sit anywhere in it: look at the whole file.
    five, hash_ = _strongest(right, 1336), _strongest(left, 1477)
    assert five[0] > 0.02 and hash_[0] > 0.02
    assert five[1] < hash_[1]  # each at the time it was pressed
    assert _strongest(left, 1336)[0] < 0.005
    assert _strongest(right, 1477)[0] < 0.005


# --- the timeline -------------------------------------------------------------


async def test_a_silent_person_still_has_a_timeline_entry(
    async_session, storage, tmp_path
):
    """Everyone in the room is named on the timeline from the start, even
    when their line never sends a sound."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent, caller = Source("agent", 24_000), Source("caller")
    room.local_participant.track_publications["agent"] = agent.pub
    room.remote_participants["caller"] = SimpleNamespace(
        identity="caller-1", track_publications={"caller": caller.pub}
    )
    rec = await CallRecorder.start(call_id, room, role_of=_role)
    assert rec is not None
    await agent.play(0.5, 700)  # the caller's line sends nothing
    rec.stop_capture()
    await rec.finish(told=True)
    call = await _call(async_session, call_id)
    speakers = {sp["speaker"] for sp in call.metadata_["recording_speakers"]}
    assert speakers == {"agent", "caller"}


async def test_a_track_the_recorder_refuses_has_no_timeline_entry(
    async_session, storage, tmp_path
):
    """A track that arrives after the capture stopped is not recorded, so
    it is not named on the timeline either."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent, late = Source("agent", 24_000), Source("late")
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room, role_of=_role)
    assert rec is not None
    await agent.play(0.3, 700)
    rec.stop_capture()
    room.emit(
        "track_subscribed", late.track, late.pub, SimpleNamespace(identity="human-x")
    )
    await rec.finish(told=True)
    call = await _call(async_session, call_id)
    speakers = {sp["speaker"] for sp in call.metadata_["recording_speakers"]}
    assert speakers == {"agent"}


@pytest.mark.parametrize(
    "limit,value",
    [
        ("MAX_RECORDINGS_PER_CPU", 0),
        ("MIN_FREE_DISK", 1 << 62),
        ("MAX_LOAD_PER_CPU", -1.0),
    ],
)
async def test_busy_host_skips_the_recording_not_the_call(
    async_session, storage, monkeypatch, limit, value
):
    monkeypatch.setattr(recording, limit, value)
    call_id = await _requested_call(async_session)

    assert await CallRecorder.start(call_id, FakeRoom()) is None
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "unavailable"
    assert call.status == "dialing"


async def test_running_recordings_count_and_dead_ones_are_swept(
    async_session, storage, spool, monkeypatch
):
    """A marker a live recorder holds counts against the cap; a marker whose
    job died is deleted once stale."""
    monkeypatch.setattr(recording.os, "cpu_count", lambda: 1)
    monkeypatch.setattr(recording, "MAX_RECORDINGS_PER_CPU", 1)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    first_id = await _requested_call(async_session)
    first = await CallRecorder.start(first_id, room)
    assert first is not None
    number_id = (await _call(async_session, first_id)).from_number_id
    dead = spool / "dead"
    dead.write_bytes(b"x")
    os.utime(dead, (0, 0))

    second = Call(
        organization_id=ORG_ID,
        from_number_id=number_id,
        from_e164="+14155551234",
        to_e164="+14155550101",
        voice_config={},
        status="dialing",
        metadata_={"recording_enabled": True, "recording_status": "requested"},
    )
    async_session.add(second)
    await async_session.commit()
    second = second.id
    assert await CallRecorder.start(second, FakeRoom()) is None
    assert not dead.exists()
    await first.finish(told=True)
    assert list(spool.iterdir()) == []


async def test_length_limit_stops_and_marks_partial(
    async_session, storage, monkeypatch
):
    monkeypatch.setattr(recording, "MAX_SECONDS", 0.3)
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(1.0, 440)
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "ready"
    assert call.metadata_["recording_partial"] is True
    assert call.recording_duration_ms < 500


def test_a_long_waveform_keeps_the_loudest_point_of_each_stretch():
    """Past WAVEFORM_POINTS blocks, each point is the loudest block of its
    stretch, so a short loud moment still shows."""
    blocks = recording.WAVEFORM_POINTS * 3
    left = bytearray(blocks)
    left[1000] = 90
    right = bytearray([5]) * blocks
    left_peaks, right_peaks = recording._waveform((left, right))
    assert len(left_peaks) == len(right_peaks) == recording.WAVEFORM_POINTS
    assert left_peaks[1000 // 3] == 90
    assert sum(left_peaks) == 90
    assert set(right_peaks) == {5}
    assert recording._waveform((bytearray(), bytearray())) == []


async def test_erasing_drops_the_waveform_with_the_audio(async_session, storage):
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.5, 440)
    await rec.finish(told=True)
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_waveform"]

    await delete_recording(call)
    await async_session.commit()

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "erased"
    assert "recording_waveform" not in call.metadata_
    assert "recording_speakers" not in call.metadata_


async def test_erased_during_the_call_keeps_no_audio(async_session, storage):
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.5, 440)

    call = await _call(async_session, call_id)
    await delete_recording(call)
    await async_session.commit()
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "erased"
    assert call.recording_s3_key is None
    assert storage.objects == {}


async def test_erased_while_uploading_deletes_the_upload(
    async_session, storage, monkeypatch
):
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.5, 440)

    upload = storage.upload_fileobj
    loop = asyncio.get_running_loop()

    async def erase():
        async with session_scope() as db:
            await delete_recording(await db.get(Call, call_id))
            await db.commit()

    def upload_then_erase(file, bucket, key, ExtraArgs=None):
        # The upload runs in a thread: erase on the call's loop meanwhile.
        upload(file, bucket, key, ExtraArgs)
        asyncio.run_coroutine_threadsafe(erase(), loop).result(timeout=10)

    monkeypatch.setattr(storage, "upload_fileobj", upload_then_erase)
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "erased"
    assert call.recording_s3_key is None
    assert storage.objects == {}


async def test_upload_failure_marks_failed_and_never_raises(async_session, storage):
    storage.fail = True
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)

    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "failed"
    assert call.recording_s3_key is None
    assert rec._file.closed and not os.path.exists(rec._marker)


async def test_dropped_audio_marks_the_recording_partial(async_session, storage):
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)
    rec._dropped = 3  # the encoder queue was full three times

    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "ready"
    assert call.metadata_["recording_partial"] is True


async def test_start_failure_marks_unavailable_and_returns_none(
    async_session, storage, monkeypatch
):
    call_id = await _requested_call(async_session)

    def broken(*args, **kwargs):
        raise RuntimeError("mixer unavailable")

    monkeypatch.setattr(recording.rtc, "AudioMixer", broken)

    assert await CallRecorder.start(call_id, FakeRoom()) is None
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "unavailable"
    assert call.status == "dialing"  # the call itself is untouched


async def test_a_delete_that_fails_leaves_the_row_for_the_sweep(
    async_session, storage, monkeypatch
):
    """Until the late upload is deleted the row is not "failed", so the
    API's stale recording sweep still finds it and deletes the object."""
    monkeypatch.setattr(recording, "FINISH_SECONDS", 0.5)
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)
    upload = storage.upload_fileobj

    def slow_upload(*args, **kwargs):
        time.sleep(1.0)
        upload(*args, **kwargs)

    def broken_delete(**kwargs):
        raise RuntimeError("storage down")

    monkeypatch.setattr(storage, "upload_fileobj", slow_upload)
    monkeypatch.setattr(storage, "delete_object", broken_delete)
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "processing"


async def test_time_with_no_audio_is_silence_in_the_file(
    async_session, storage, tmp_path
):
    """The mixer writes a block only when a track sends a frame. The agent's
    track sends silence frames while the agent is quiet, so the file follows
    the call clock and later audio sits at its real time."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)
    await asyncio.sleep(1.5)  # no track sends anything
    await agent.play(0.3, 880)
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    key = call.metadata_["recording_object_key"]
    left, _ = _decode(storage.objects[key], tmp_path / "gap.ogg")
    late = _heard(left, 880)
    assert late and min(late) >= 1.5  # not right after the first tone
    assert call.recording_duration_ms >= 1900


async def test_blocks_dropped_at_the_end_are_silence(async_session, storage, tmp_path):
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)
    rec.stop_capture()
    rec._dropped, rec._gap = 10, 10  # the encoder queue was full at the end
    samples_before = rec._out["samples"]
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_partial"] is True
    assert rec._out["samples"] >= samples_before + 10 * 2400


async def test_cancel_after_the_claim_never_leaves_it_recording(
    async_session, storage, monkeypatch
):
    call_id = await _requested_call(async_session)

    def cancelled():
        raise asyncio.CancelledError  # the caller's start deadline hit

    monkeypatch.setattr(recording, "_over_limits", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await CallRecorder.start(call_id, FakeRoom())
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "unavailable"


async def test_a_stalled_track_lets_the_mix_catch_up():
    """A track that sends nothing (muted, unpublished) must not hold each
    block for a full block length: the mix then never catches up on the
    live tracks, and their buffers overflow and drop speech."""
    blocks = 20
    frame = recording.SAMPLE_RATE * recording.FRAME_MS // 1000
    stalled_forever = asyncio.Event()

    async def stalled():
        await stalled_forever.wait()
        yield rtc.AudioFrame.create(recording.SAMPLE_RATE, 2, frame)

    async def backlog():
        # Audio that queued up while the mix was behind: all ready at once.
        for _ in range(blocks * recording.BLOCK_MS // recording.FRAME_MS):
            yield rtc.AudioFrame.create(recording.SAMPLE_RATE, 2, frame)

    mixer = recording._new_mixer()
    mixer.add_stream(stalled())
    mixer.add_stream(backlog())
    times = [time.monotonic()]
    try:
        for _ in range(blocks):
            await asyncio.wait_for(mixer.__anext__(), timeout=5)
            times.append(time.monotonic())
    finally:
        stalled_forever.set()
        await mixer.aclose()
    # The median block: a busy test machine that pauses this event loop
    # makes a few blocks slow, never most of them.
    each = statistics.median(b - a for a, b in itertools.pairwise(times))
    assert each < 0.8 * recording.BLOCK_MS / 1000


def test_dropped_blocks_become_silence_so_file_time_stays_call_time(tmp_path):
    blocks: queue.Queue = queue.Queue()
    tone = np.full((1, 2 * recording.SAMPLE_RATE // 10), 1000, dtype=np.int16)
    blocks.put((0, tone))
    blocks.put((3, tone))  # three blocks dropped before this one
    done = threading.Event()
    done.set()
    out: dict = {"samples": 0}
    file = io.BytesIO()

    recording._encode(file, blocks, done, out)

    assert out["samples"] == 5 * recording.SAMPLE_RATE // 10
    left, _ = _decode(file.getvalue(), tmp_path / "gap.ogg")
    assert abs(left.size - 5 * 4800) <= 4800  # decoded at 48 kHz, 0.5 s


@pytest.mark.parametrize(
    "metadata,bucket,expected",
    [
        ({"recording_enabled": False, "recording_status": "disabled"}, "b", "disabled"),
        (
            {"recording_enabled": True, "recording_status": "requested"},
            "",
            "unavailable",
        ),
    ],
)
async def test_calls_that_record_nothing(
    async_session, storage, monkeypatch, metadata, bucket, expected
):
    monkeypatch.setattr(settings, "s3_bucket", bucket)
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = metadata
    await async_session.commit()

    assert await CallRecorder.start(call_id, FakeRoom()) is None
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == expected


async def test_upload_past_the_deadline_is_deleted(async_session, storage, monkeypatch):
    """A failed recording keeps no audio, even when its upload lands late."""
    monkeypatch.setattr(recording, "FINISH_SECONDS", 0.5)
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)
    upload = storage.upload_fileobj

    def slow_upload(*args, **kwargs):
        time.sleep(1.0)
        upload(*args, **kwargs)

    monkeypatch.setattr(storage, "upload_fileobj", slow_upload)
    await rec.finish(told=True)

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "failed"
    assert storage.objects == {}
    assert storage.deleted == [call.metadata_["recording_object_key"]]


async def test_cancel_while_waiting_on_the_upload_reaches_the_caller():
    """A cancel of the finishing task stops the wait for a late upload,
    and is never taken for a failed upload."""
    upload = asyncio.get_running_loop().create_future()
    rec = SimpleNamespace(_upload=upload, call_id=UUID(int=1), key="k")
    task = asyncio.create_task(CallRecorder._delete_upload(rec))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not upload.cancelled()  # the shield kept the upload going


async def test_a_failed_upload_after_an_earlier_cancel_is_still_deleted(storage):
    """finish() cleans up after its own cancel: a failed upload then still
    goes on to the delete instead of re-raising."""
    upload = asyncio.get_running_loop().create_future()
    upload.set_exception(RuntimeError("upload failed"))
    rec = SimpleNamespace(_upload=upload, call_id=UUID(int=1), key="k")

    async def after_a_cancel() -> bool:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # cancelling() stays 1, as in finish()'s cleanup
        return await CallRecorder._delete_upload(rec)  # type: ignore[arg-type]

    task = asyncio.create_task(after_a_cancel())
    await asyncio.sleep(0)
    task.cancel()
    assert await task is True
    assert storage.deleted == ["k"]


async def test_cancel_during_finish_marks_failed_and_reaches_the_caller(
    async_session, storage, monkeypatch
):
    """A shutdown that cancels finish() still marks the recording failed and
    deletes the file, then the cancel reaches the caller."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)
    finishing = asyncio.Event()

    async def slow_finish(_told):
        finishing.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(rec, "_finish", slow_finish)
    task = asyncio.create_task(rec.finish(told=True))
    await finishing.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "failed"
    assert rec._file.closed and not os.path.exists(rec._marker)


async def test_a_cancel_not_sent_to_finish_is_not_raised(
    async_session, storage, monkeypatch
):
    """A step inside finish() that ends on its own cancel is a failed
    recording, not a cancel of the shutdown chain, even after the chain
    caught an earlier cancel."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    agent = Source("agent", 24_000)
    room.local_participant.track_publications["agent"] = agent.pub
    rec = await CallRecorder.start(call_id, room)
    await agent.play(0.3, 440)

    async def cancelled_step(_told):
        raise asyncio.CancelledError

    monkeypatch.setattr(rec, "_finish", cancelled_step)

    async def after_a_cancel() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # cancelling() stays 1, as in the shutdown chain's finally
        await rec.finish(told=True)

    task = asyncio.create_task(after_a_cancel())
    await asyncio.sleep(0)
    task.cancel()
    await task  # no CancelledError

    call = await _call(async_session, call_id)
    assert call.metadata_["recording_status"] == "failed"
    assert rec._file.closed and not os.path.exists(rec._marker)


def test_a_notice_that_ends_after_the_caller_dropped_off_tells_nobody():
    """A lost connection is no normal hang-up, so the call is not marked as
    ending and the notice can still play out, to an empty line."""
    state: dict = {}
    agent.handle_sip_disconnect(
        SimpleNamespace(shutdown=lambda reason: None),
        SimpleNamespace(
            identity="caller",
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            disconnect_reason=rtc.DisconnectReason.CONNECTION_TIMEOUT,
        ),
        {"status": None, "end_reason": None},
        state,
        uuid4(),
    )
    assert not state.get("ending")
    recording.mark_recording_told(state)
    assert not recording.recording_told(state).is_set()


async def test_the_file_keeps_the_call_clock_while_nobody_sends_audio(
    async_session, storage, tmp_path
):
    """No track in the first second, then a person who mutes for a second
    before the agent is set up: every sound is where the timeline says."""
    call_id = await _requested_call(async_session)
    room = FakeRoom()
    rec = await CallRecorder.start(call_id, room, role_of=_role)
    await asyncio.sleep(1.0)
    caller = Source("caller")
    room.emit(
        "track_subscribed",
        caller.track,
        caller.pub,
        SimpleNamespace(identity="caller-1"),
    )
    await caller.play(0.6, 300)
    room.emit("track_unsubscribed", caller.track, caller.pub, None)
    await asyncio.sleep(1.0)
    back = Source("back")
    room.emit(
        "track_subscribed",
        back.track,
        back.pub,
        SimpleNamespace(identity="caller-1"),
    )
    await back.play(0.6, 700)
    rec.stop_capture()
    await rec.finish(told=True)

    meta = (await _call(async_session, call_id)).metadata_
    (path,) = storage.objects
    _, right = _decode(storage.objects[path], tmp_path / "call.ogg")
    (first, _), (second, _) = meta["recording_speakers"][0]["active_ms"]
    assert first >= 1000 and second >= first + 1500
    assert abs(_heard(right, 300)[0] - first / 1000) < 0.35
    assert abs(_heard(right, 700)[0] - second / 1000) < 0.35


async def test_a_call_with_no_track_has_no_recording(async_session, storage):
    call_id = await _requested_call(async_session)
    rec = await CallRecorder.start(call_id, FakeRoom(), role_of=_role)
    await asyncio.sleep(0.3)
    rec.stop_capture()
    await rec.finish(told=True)
    meta = (await _call(async_session, call_id)).metadata_
    assert meta["recording_status"] == "failed" and not storage.objects


@pytest.mark.parametrize(
    "played, tries, told",
    [([True], 1, True), ([False, True], 2, True), ([False, False], 2, False)],
)
async def test_a_notice_that_did_not_play_is_said_once_more(played, tries, told):
    state: dict = {}
    said = iter(played)
    count = 0

    async def say() -> bool:
        nonlocal count
        count += 1
        return next(said)

    await recording.tell_recording(state, say)
    assert count == tries
    assert recording.recording_told(state).is_set() is told


@pytest.mark.parametrize(
    ("days", "folder"),
    [
        (7, "recordings/7d"),
        (30, "recordings/30d"),
        (365, "recordings/365d"),
        (None, "recordings-kept"),
    ],
)
async def test_the_file_goes_to_the_folder_of_its_period(
    async_session, storage, days, folder
):
    """Object storage expires each period's folder by its own rule. A
    recording kept while the account is open goes outside ``recordings/``,
    where no expiry rule reaches it."""
    call_id = await _requested_call(async_session, days)
    rec = await CallRecorder.start(call_id, FakeRoom(), role_of=_role)
    assert rec is not None
    call = await _call(async_session, call_id)
    assert call.metadata_["recording_object_key"] == (
        f"{folder}/{ORG_ID}/{call_id}/audio.ogg"
    )
    rec.stop_capture()
    await rec.finish(told=True)
