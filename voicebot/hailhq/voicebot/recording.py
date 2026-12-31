"""Best-effort call recording. Failures never own the call.

Two recorders write the same object key and status fields, so the console,
API, personal data export and deletion read both the same way
(:data:`RECORDED_BY` picks one):

- ``"hail"`` (:class:`CallRecorder`): this job process records every audio
  track in the room into one stereo Ogg/Opus file and uploads it at call end.
  It records from the answer on, and uploads only when the person was told
  the call is recorded (:func:`recording_told`); else the audio is deleted.
- ``"livekit"`` (:func:`start_recording`, :func:`stop_recording`): a LiveKit
  room composite Egress. It spends LiveKit's monthly recording minutes. An
  Egress uploads by itself, so it starts only once the person was told.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import queue
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import IO, Any
from uuid import UUID

import av
import numpy as np
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.models import Call
from hailhq.core.recordings import (
    EGRESS_TERMINAL,
    apply_egress_info,
    link_recording,
    recording_retention_days,
    recording_state,
    recording_storage,
)
from livekit import api, rtc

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


async def will_record(call_id: UUID) -> bool:
    """True when the agent records this call: the call is set to record
    and this deploy can store recordings (as :func:`_claim_recording`
    checks). The agent then says so in its opening. A read error counts as
    recorded: a notice for a call that ends up unrecorded is better than a
    recording nobody was told about."""
    if not settings.hail_recording_enabled or not settings.s3_bucket:
        return False
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id)
            return bool(call and (call.metadata_ or {}).get("recording_enabled"))
    except Exception:
        logger.exception("call_id=%s recording state unreadable", call_id)
        return True


def recording_told(state: dict[str, Any]) -> asyncio.Event:
    """Set once the person on this call was told it is recorded. ``state``
    is the call's ``bridge_state``. Starts unset, and only a notice that
    really played sets it (:func:`mark_recording_told`): every other ending
    (a hang-up before it, a failed notice, a crash) keeps no audio."""
    return state.setdefault("recording_told", asyncio.Event())


def mark_recording_told(state: dict[str, Any]) -> None:
    """The recording notice played to its end. Not once the call is ending
    or the caller dropped off: nobody heard it then."""
    if not (state.get("ending") or state.get("caller_left")):
        recording_told(state).set()


async def tell_recording(
    state: dict[str, Any], say: Callable[[], Awaitable[bool]]
) -> None:
    """Say the recording notice with ``say`` (True when it played to its
    end), and once more when it did not: without it the whole call keeps no
    audio."""
    for _ in range(2):
        if state.get("ending") or state.get("caller_left"):
            return
        if await say():
            mark_recording_told(state)
            return
    logger.warning("the recording notice did not play: no audio kept")


class _OnePerMinute(logging.Filter):
    """rtc.AudioMixer warns on every block a track sends nothing (a stalled
    track: several lines a second). Keep one a minute."""

    def __init__(self) -> None:
        super().__init__()
        self._last = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        if not str(record.msg).startswith("AudioMixer: stream"):
            return True
        now = time.monotonic()
        if now - self._last < 60:
            return False
        self._last = now
        return True


logging.getLogger("livekit").addFilter(_OnePerMinute())

# Who records a call. A code setting, not an env var.
# "hail": this voicebot records the call itself (CallRecorder).
# "livekit": LiveKit Egress records it (start_recording, stop_recording).
# It spends LiveKit's monthly recording minutes. Kept one release as the way
# back, then removed.
RECORDED_BY = "hail"

# --- The file -------------------------------------------------------------
# Stereo Ogg/Opus, like LiveKit's dual-channel recordings: the agent on the
# left channel, everyone else on the right (callers, handover contacts,
# their ring tones, hold music, keypad tones). Every browser plays stereo
# Opus; Safari did not decode 4 or more channels in our test.
AGENT_CHANNEL = 0
OTHERS_CHANNEL = 1
CHANNELS = "agent,others"
# Phone audio carries nothing above 8 kHz and speech voices nothing above
# 12 kHz, so mixing at 24 kHz keeps all of it at lower CPU than 48 kHz.
# Opus files always decode at 48 kHz.
SAMPLE_RATE = 24_000
BIT_RATE = 48_000  # both channels together
# libopus effort, 0 to 10 (default 10). Below 5 libopus skips its signal
# analysis: 3 costs a third of 5 in CPU, and on real speech it kept the
# same quality in our test (decoded SNR 21.3 dB at 3, 19.9 dB at 10).
OPUS_COMPLEXITY = 3
# One mixer block, and the track frames that fill it. Longer frames mean
# fewer wakeups on the call's event loop, but frames must stay well under
# MIXER_WAIT_MS: a frame that arrives at the wait limit makes the mix drift.
BLOCK_MS = 100
FRAME_MS = 20
# How long the mixer waits for a track's next frame before it counts that
# track as silent for the block (rtc.AudioMixer stream_timeout_ms). It is
# shorter than a block: a stalled track (muted, unpublished, an agent with
# nothing to say) then costs each block less than the block's own length,
# so the mix catches up on live tracks instead of falling behind until
# their buffers overflow. It is still 2.5 frames, so a live track's next
# frame arrives well inside it.
MIXER_WAIT_MS = BLOCK_MS // 2

# --- Limits, so recording never hurts live calls ----------------------------
# Memory: each track keeps at most 2 s, the encoder queue at most 5 s. Past
# that, audio is dropped (the recording is marked partial); the call never
# waits on the recorder.
TRACK_BUFFER_BLOCKS = 20
ENCODE_QUEUE_BLOCKS = 50
# CPU: a new call is not recorded (status "unavailable") when this many
# recordings per CPU already run in this voicebot (counted by their spool
# files), or when the 1-minute load per CPU is above MAX_LOAD_PER_CPU. Both
# count the CPUs the system reports (os.cpu_count), not a container CPU
# limit. One recorded call costs
# about 2 CPU-seconds per call-minute on an Apple M5 (measured) and an
# estimated 4 to 5 on a cloud vCPU, so 3 per CPU stay under a quarter of
# the CPU.
MAX_RECORDINGS_PER_CPU = 3
MAX_LOAD_PER_CPU = 1.0
# Disk: the audio is an open file with no name in SPOOL_DIR, only until
# upload (about 360 KB per call-minute): it is gone the moment its job
# process ends, also on a crash. An empty marker file next to it counts the
# running recordings. A call is not recorded below MIN_FREE_DISK; a recording
# stops (partial) below STOP_FREE_DISK or after MAX_SECONDS of audio
# (10 h, about 220 MB).
SPOOL_DIR = os.path.join(tempfile.gettempdir(), "hail-recordings")
MIN_FREE_DISK = 2 * 1024**3
STOP_FREE_DISK = 1024**3
MAX_SECONDS = 10 * 3600
# Checked every this many blocks (5 s).
LIMIT_CHECK_BLOCKS = 50
# A marker no recorder holds (its job process died) is deleted after this.
STALE_FILE_SECONDS = 3600
# Upload and status write at call end, after billing. The job process does
# not wait longer than this for the recording.
FINISH_SECONDS = 30.0
# After a failed finish, how long to wait for an upload still running before
# deleting what it wrote.
UPLOAD_GRACE_SECONDS = 20.0
# Upload speed the finish deadline assumes (8 Mbit/s): a 1 hour call (22 MB)
# gets FINISH_SECONDS + 22 s.
UPLOAD_BYTES_PER_SECOND = 1_000_000
# A failed recording's upload is deleted within this, or the API's stale
# recording sweep deletes it later.
DELETE_SECONDS = 15.0


def _finish_deadline(file_bytes: int) -> float:
    return FINISH_SECONDS + file_bytes / UPLOAD_BYTES_PER_SECOND


# The longest a recording can take after its call ends: the finish deadline
# of a file at the length limit, then a late upload and its delete.
LONGEST_FINISH_SECONDS = (
    _finish_deadline(MAX_SECONDS * BIT_RATE // 8)
    + UPLOAD_GRACE_SECONDS
    + DELETE_SECONDS
)

# --- Who spoke when ---------------------------------------------------------
# Per person, the stretches of the call with sound on their track (speech,
# or hold music on a caller's line). RMS of int16 samples; 300 is about
# -40 dBFS, above phone line noise. Shorter gaps than MIN_GAP_MS join.
ACTIVE_RMS = 300
MIN_GAP_MS = 400
MAX_SEGMENTS = 2000

# --- The waveform ---------------------------------------------------------
# The console draws the recording's waveform from these, so it can stream
# the audio instead of downloading and decoding the whole file first. Per
# channel, the loudest sample of each stretch, 0 to 100 (percent of full
# scale). WAVEFORM_POINTS per channel is about 4 KB of JSON, more than a
# drawer's width in bars.
WAVEFORM_POINTS = 600

# Keypad tones (standard DTMF pairs, Hz). Phones send keys as signals, not
# sound, so the recorder writes the tone people would hear.
DTMF_HZ = {
    "1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "A": (697, 1633),
    "4": (770, 1209), "5": (770, 1336), "6": (770, 1477), "B": (770, 1633),
    "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "C": (852, 1633),
    "*": (941, 1209), "0": (941, 1336), "#": (941, 1477), "D": (941, 1633),
}  # fmt: skip
DTMF_MS = 100

# The recorder of each room in this process, for note_dtmf.
_recorders: dict[int, CallRecorder] = {}


async def _claim_recording(call_id: UUID, status: str, **values) -> str | None:
    """Move a requested recording to ``status`` and return its object key.

    None when the call records nothing: not enabled, already claimed, or
    recording is off on this deploy (then the call reads ``unavailable``).
    """
    async with session_scope() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        if call is None or not (call.metadata_ or {}).get("recording_enabled"):
            return None
        if (call.metadata_ or {}).get("recording_status") != "requested":
            return None
        if not settings.hail_recording_enabled or not settings.s3_bucket:
            await recording_state(db, call_id, recording_status="unavailable")
            await db.commit()
            return None
        days = recording_retention_days(call)
        key = f"recordings/{days}d/{call.organization_id}/{call_id}/audio.ogg"
        await recording_state(
            db, call_id, recording_status=status, recording_object_key=key, **values
        )
        await db.commit()
    return key


def _free_disk() -> int:
    stat = os.statvfs(SPOOL_DIR)
    return stat.f_bavail * stat.f_frsize


def _held(path: str) -> bool:
    """True while a live recorder holds this marker (its lock dies with it)."""
    try:
        with open(path, "rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def _over_limits() -> str | None:
    """Why a new recording must not start, or None. Also deletes markers
    that a dead job process left behind."""
    os.makedirs(SPOOL_DIR, exist_ok=True)
    if _free_disk() < MIN_FREE_DISK:
        return "low disk space"
    cpus = os.cpu_count() or 1
    if os.getloadavg()[0] / cpus > MAX_LOAD_PER_CPU:
        return "CPU busy"
    running = 0
    for name in os.listdir(SPOOL_DIR):
        path = os.path.join(SPOOL_DIR, name)
        if _held(path):
            running += 1
            continue
        try:
            if time.time() - os.path.getmtime(path) > STALE_FILE_SECONDS:
                os.unlink(path)
        except OSError:
            pass
    if running >= MAX_RECORDINGS_PER_CPU * cpus:
        return f"{running} recordings already running"
    return None


def note_dtmf(room: rtc.Room, digit: str) -> None:
    """The agent pressed a key: write its tone on the agent's channel."""
    recorder = _recorders.get(id(room))
    if recorder is not None:
        recorder._add_tone(digit, AGENT_CHANNEL)


def _stereo(mono: np.ndarray, channel: int) -> rtc.AudioFrame:
    both = np.zeros((mono.size, 2), dtype=np.int16)
    both[:, channel] = mono
    return rtc.AudioFrame(both.tobytes(), SAMPLE_RATE, 2, mono.size)


class _Activity:
    """When one person had sound on their track, in ms from the file start."""

    def __init__(self, speaker: str, channel: int) -> None:
        self.speaker = speaker
        self.channel = channel
        self.segments: list[list[int]] = []
        self._start: int | None = None
        self._end = 0

    def feed(self, mono: np.ndarray, at_ms: int) -> None:
        if np.sqrt(np.mean(mono.astype(np.float32) ** 2)) < ACTIVE_RMS:
            return
        if self._start is None or at_ms - self._end > MIN_GAP_MS:
            self._close()
            self._start = at_ms
        self._end = at_ms + FRAME_MS

    def _close(self) -> None:
        if self._start is not None and len(self.segments) < MAX_SEGMENTS:
            self.segments.append([self._start, self._end])
        self._start = None

    def result(self) -> dict:
        self._close()
        return {
            "speaker": self.speaker,
            "channel": "left" if self.channel == AGENT_CHANNEL else "right",
            "active_ms": self.segments,
        }


def _waveform(levels: tuple[bytearray, ...]) -> list[list[int]]:
    """Per channel, at most WAVEFORM_POINTS peaks: the loudest block level of
    each equal stretch of the file."""
    count = len(levels[0])
    if count == 0:
        return []
    points = min(count, WAVEFORM_POINTS)
    starts = np.arange(points) * count // points
    return [
        np.maximum.reduceat(np.frombuffer(level, dtype=np.uint8), starts).tolist()
        for level in levels
    ]


def _encode(
    file: IO[bytes], blocks: queue.Queue, done: threading.Event, out: dict
) -> None:
    """Encoder thread: Opus blocks into an Ogg file until ``done`` and empty.

    Each item is ``(gap, block)``: ``gap`` dropped blocks before ``block``,
    written as silence. Each block also adds its loudest sample per channel,
    0 to 100, to ``out["levels"]``: one byte per channel per block.

    PyAV releases the GIL while libopus encodes, so encoding does not delay
    the call's event loop. On Linux the thread also runs at a lower priority
    than the call.
    """
    if sys.platform == "linux":
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except OSError:
            pass
    levels = out.setdefault("levels", (bytearray(), bytearray()))
    container = None
    try:
        container = av.open(file, "w", format="ogg")
        stream = container.add_stream(
            "libopus",
            rate=SAMPLE_RATE,
            options={"compression_level": str(OPUS_COMPLEXITY)},
        )
        stream.layout = "stereo"
        stream.bit_rate = BIT_RATE
        while True:
            try:
                item = blocks.get(timeout=0.2)
            except queue.Empty:
                if done.is_set():
                    break
                continue
            gap, block = item
            for data in [np.zeros_like(block)] * gap + [block]:
                frame = av.AudioFrame.from_ndarray(data, format="s16", layout="stereo")
                frame.sample_rate = SAMPLE_RATE
                frame.pts = out["samples"]
                out["samples"] += data.shape[1] // 2
                for packet in stream.encode(frame):
                    container.mux(packet)
            # After the encode: a failed encode adds no points the file lacks.
            peaks = np.abs(block.reshape(-1, 2).astype(np.int32)).max(axis=0)
            for channel, level in enumerate(levels):
                level.extend(bytes(gap))
                level.append(min(100, int(peaks[channel]) * 100 // 32767))
        for packet in stream.encode(None):
            container.mux(packet)
    except Exception:
        out["error"] = True
        logger.warning("recording encoder failed", exc_info=True)
    finally:
        if container is not None:
            try:
                container.close()
                file.flush()
            except Exception:
                out["error"] = True
                logger.warning("recording file close failed", exc_info=True)


class CallRecorder:
    """Records one call inside the job process: one stereo Ogg/Opus file.

    Left: the agent's own published track, which carries only the speech
    that actually played. While it is muted (the handover pickup mutes it),
    its frames count as silence. Right: every remote audio track, so every
    caller, handover contact, ring tone, hold music and background sound.
    Keypad presses are written as their tones. Every error is logged and
    ends the recording, never the call.
    """

    def __init__(
        self,
        call_id: UUID,
        room: rtc.Room,
        key: str,
        role_of: Callable[[str], str],
    ) -> None:
        self.call_id = call_id
        self.key = key
        self._room = room
        self._role_of = role_of
        self._capturing = True
        self._dropped = 0
        self._limited = False
        self._t0 = time.monotonic()
        # Wall clock of the file start: the console places transcript lines
        # on the file from it. The claim time is earlier by a database write.
        self._started_at = time.time()
        self._tracks: dict[str, tuple[rtc.AudioStream, AsyncIterator]] = {}
        self._speakers: dict[str, _Activity] = {}
        self._closing: set[asyncio.Task] = set()
        os.makedirs(SPOOL_DIR, exist_ok=True)
        # The audio has no name on disk: nothing can open it, and the system
        # deletes it when this process ends, however it ends.
        self._file: IO[bytes] = tempfile.TemporaryFile(dir=SPOOL_DIR)  # noqa: SIM115
        try:
            fd, self._marker = tempfile.mkstemp(prefix=f"{call_id}-", dir=SPOOL_DIR)
        except BaseException:
            self._file.close()
            raise
        # Held until the recording ends: other job processes count it as a
        # running recording, and never delete it as stale.
        self._lock = os.fdopen(fd, "rb")
        try:
            # Blocking: another process's _held() check takes this lock for
            # a moment on a new file; a non-blocking try would fail then.
            fcntl.flock(self._lock, fcntl.LOCK_EX)
        except BaseException:
            self._remove_file()
            raise
        self._blocks: queue.Queue = queue.Queue(maxsize=ENCODE_QUEUE_BLOCKS)
        self._done = threading.Event()
        self._out: dict = {"samples": 0, "error": False}
        self._encoder = threading.Thread(
            target=_encode,
            args=(self._file, self._blocks, self._done, self._out),
            name=f"recording-{call_id}",
            daemon=True,
        )
        try:
            self._mixer = _new_mixer()
        except BaseException:
            # start() gets no recorder to clean up: remove the file here.
            self._remove_file()
            raise
        self._pump_task: asyncio.Task | None = None
        self._gap = 0  # dropped blocks not yet written as silence
        self._upload: asyncio.Future | None = None

    @classmethod
    async def start(
        cls,
        call_id: UUID,
        room: rtc.Room,
        role_of: Callable[[str], str] = lambda identity: "caller",
    ) -> CallRecorder | None:
        """Start recording an answered call, from its first second: before
        the person is told, so :meth:`finish` needs to know whether they
        were. None when it records nothing.

        ``role_of`` names a remote participant for the timeline, from its
        identity: ``caller``, ``handover_contact``, ...
        """
        recorder: CallRecorder | None = None
        try:
            key = await _claim_recording(
                call_id, "recording", recording_started_at=time.time()
            )
            if key is None:
                return None
            reason = _over_limits()
            if reason is not None:
                logger.warning(
                    "not recording call_id=%s: %s; the call goes on",
                    call_id,
                    reason,
                )
                await _set_status(call_id, "unavailable")
                return None
            recorder = cls(call_id, room, key, role_of)
            recorder._start()
            return recorder
        except BaseException as exc:
            # Also on cancellation: never leave the row "recording".
            logger.warning(
                "recording start failed for call_id=%s; continuing call",
                call_id,
                exc_info=True,
            )
            if recorder is not None:
                try:
                    await recorder._close_capture()
                except Exception:
                    logger.warning(
                        "recording capture close failed for call_id=%s",
                        call_id,
                        exc_info=True,
                    )
                recorder._remove_file()
            # The claim may have committed before a cancel reached it.
            await _give_up(call_id)
            if not isinstance(exc, Exception):
                raise
            return None

    async def _clock_silence(self) -> AsyncIterator[rtc.AudioFrame]:
        """Silence at the pace of the call clock, from the recording's start.
        The mixer gives nothing while no track sends audio (before the first
        one, a person who muted or left while the agent is not set up yet):
        this keeps the file as long as the timeline."""
        frame = _stereo(np.zeros(SAMPLE_RATE * FRAME_MS // 1000, np.int16), 0)
        sent = 0
        while True:
            sent += 1
            due = self._t0 + sent * FRAME_MS / 1000
            await asyncio.sleep(max(0.0, due - time.monotonic()))
            yield frame

    def _start(self) -> None:
        self._encoder.start()
        self._mixer.add_stream(self._clock_silence())
        self._pump_task = asyncio.create_task(self._pump())
        room = self._room
        _recorders[id(room)] = self
        for pub in room.local_participant.track_publications.values():
            self._add_local(pub, pub.track)
        for participant in room.remote_participants.values():
            for pub in participant.track_publications.values():
                if pub.track is not None:
                    self._on_subscribed(pub.track, pub, participant)
        room.on("local_track_published", self._add_local)
        room.on("track_subscribed", self._on_subscribed)
        room.on("track_unsubscribed", self._on_unsubscribed)
        room.on("sip_dtmf_received", self._on_dtmf)

    def _speaker(self, identity: str, role: str, channel: int) -> _Activity:
        activity = self._speakers.get(identity)
        if activity is None:
            taken = sum(
                1
                for a in self._speakers.values()
                if a.speaker == role or a.speaker.startswith(f"{role}_")
            )
            name = role if not taken else f"{role}_{taken + 1}"
            activity = self._speakers[identity] = _Activity(name, channel)
        return activity

    def _add_local(self, pub, track) -> None:
        # The handover pickup mutes the agent's track while a sentence still
        # drains from its source: nobody hears it, so the file does not either.
        if track is not None:
            self._add_track(
                track,
                AGENT_CHANNEL,
                self._speaker("", "agent", AGENT_CHANNEL),
                silent=lambda: track.muted,
            )

    def _on_subscribed(self, track, pub, participant) -> None:
        if getattr(track, "kind", None) != rtc.TrackKind.KIND_AUDIO:
            return  # No timeline entry for a track the file never holds.
        try:
            identity = participant.identity
            role = self._role_of(identity)
        except Exception:
            identity, role = track.sid, "participant"
        if (
            not self._capturing
            or track.kind != rtc.TrackKind.KIND_AUDIO
            or track.sid in self._tracks
        ):
            return  # Not recorded: no timeline entry either.
        # A call flow ring leg joins this room only once it passed its answer
        # check, after the recording notice (hailhq.voicebot.ring_room).
        self._add_track(
            track, OTHERS_CHANNEL, self._speaker(identity, role, OTHERS_CHANNEL)
        )

    def _on_unsubscribed(self, track, pub, participant) -> None:
        try:
            entry = self._tracks.pop(track.sid, None)
            if entry is not None:
                self._mixer.remove_stream(entry[1])
                self._close_later(entry[0])
        except Exception:
            logger.warning(
                "recording track removal failed for call_id=%s",
                self.call_id,
                exc_info=True,
            )

    def _on_dtmf(self, event: rtc.SipDTMF) -> None:
        self._add_tone(event.digit, OTHERS_CHANNEL)

    def _add_tone(self, digit: str, channel: int) -> None:
        try:
            pair = DTMF_HZ.get((digit or "").upper())
            if pair is None or not self._capturing:
                return
            t = np.arange(SAMPLE_RATE * DTMF_MS // 1000) / SAMPLE_RATE
            tone = np.sin(2 * np.pi * pair[0] * t) + np.sin(2 * np.pi * pair[1] * t)
            mono = (tone * 6000).astype(np.int16)
            size = SAMPLE_RATE * FRAME_MS // 1000

            async def frames() -> AsyncIterator[rtc.AudioFrame]:
                for i in range(0, mono.size, size):
                    yield _stereo(mono[i : i + size], channel)

            self._mixer.add_stream(frames())
        except Exception:
            logger.warning(
                "recording could not add a key tone for call_id=%s",
                self.call_id,
                exc_info=True,
            )

    def _add_track(
        self,
        track,
        channel: int,
        activity: _Activity,
        silent: Callable[[], bool] = lambda: False,
    ) -> bool:
        """Mix ``track`` into the file. True when it was added."""
        try:
            if (
                not self._capturing
                or track.kind != rtc.TrackKind.KIND_AUDIO
                or track.sid in self._tracks
            ):
                return False
            stream = rtc.AudioStream.from_track(
                track=track,
                sample_rate=SAMPLE_RATE,
                num_channels=1,
                frame_size_ms=FRAME_MS,
                capacity=TRACK_BUFFER_BLOCKS * BLOCK_MS // FRAME_MS,
            )
            frames = self._track_frames(stream, channel, activity, silent)
            self._tracks[track.sid] = (stream, frames)
            self._mixer.add_stream(frames)
            return True
        except Exception:
            logger.warning(
                "recording could not add a track for call_id=%s",
                self.call_id,
                exc_info=True,
            )
            return False

    async def _track_frames(
        self,
        stream: rtc.AudioStream,
        channel: int,
        activity: _Activity,
        silent: Callable[[], bool],
    ) -> AsyncIterator[rtc.AudioFrame]:
        """A track's frames on its channel; silence while ``silent()``."""
        async for event in stream:
            mono = np.frombuffer(event.frame.data, dtype=np.int16)
            if silent():
                mono = np.zeros_like(mono)
            elif self._capturing:
                # After capture stops the mixer still pulls frames that never
                # reach the file: keep them out of the timeline too.
                activity.feed(mono, int((time.monotonic() - self._t0) * 1000))
            yield _stereo(mono, channel)

    def _close_later(self, stream: rtc.AudioStream) -> None:
        task = asyncio.create_task(stream.aclose())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _limit_reached(self, blocks: int) -> bool:
        try:
            if blocks * BLOCK_MS >= MAX_SECONDS * 1000:
                reason = "length limit"
            elif blocks % LIMIT_CHECK_BLOCKS == 0 and _free_disk() < STOP_FREE_DISK:
                reason = "low disk space"
            else:
                return False
        except OSError:
            return False
        logger.warning(
            "recording stopped for call_id=%s: %s; the call goes on",
            self.call_id,
            reason,
        )
        self._limited = True
        return True

    async def _pump(self) -> None:
        """Mixed blocks to the encoder queue. Never waits on the encoder."""
        filed = 0  # blocks in the file, silence included
        try:
            async for frame in self._mixer:
                if not self._capturing:
                    break
                if self._limit_reached(filed):
                    self._capturing = False
                    break
                # Dropped blocks become silence, so the file follows the call
                # clock like the timeline. Quiet time needs nothing:
                # _clock_silence fills it.
                filed += 1
                block = np.frombuffer(frame.data, dtype=np.int16).reshape(1, -1)
                try:
                    self._blocks.put_nowait((self._gap, block))
                    self._gap = 0
                except queue.Full:
                    self._dropped += 1
                    self._gap += 1
        except Exception:
            self._out["error"] = True
            logger.warning(
                "recording mixer failed for call_id=%s", self.call_id, exc_info=True
            )

    def stop_capture(self) -> None:
        """The call ended: add no more audio. Safe to call more than once."""
        self._capturing = False

    async def _close_capture(self) -> None:
        self._capturing = False
        if _recorders.get(id(self._room)) is self:
            del _recorders[id(self._room)]
        for event, handler in (
            ("local_track_published", self._add_local),
            ("track_subscribed", self._on_subscribed),
            ("track_unsubscribed", self._on_unsubscribed),
            ("sip_dtmf_received", self._on_dtmf),
        ):
            try:
                self._room.off(event, handler)
            except Exception:
                pass
        try:
            await self._mixer.aclose()
            if self._pump_task is not None:
                self._pump_task.cancel()
                await asyncio.gather(self._pump_task, return_exceptions=True)
            streams = [stream for stream, _ in self._tracks.values()]
            self._tracks.clear()
            await asyncio.gather(
                *(stream.aclose() for stream in streams),
                *self._closing,
                return_exceptions=True,
            )
            if self._gap:
                # Blocks dropped at the very end: silence too, so the file is as
                # long as the call. The encoder is draining, so the wait is short.
                silence = np.zeros((1, 2 * SAMPLE_RATE * BLOCK_MS // 1000), np.int16)
                try:
                    await asyncio.to_thread(
                        self._blocks.put, (self._gap - 1, silence), True, 5
                    )
                except queue.Full:
                    pass
                self._gap = 0
        finally:
            # Also on an error or a cancel: the encoder thread must end.
            self._done.set()

    def _remove_file(self) -> None:
        """Closing the audio file deletes it: it has no name."""
        try:
            self._file.close()
        except (OSError, ValueError):
            pass
        try:
            os.unlink(self._marker)
        except OSError:
            pass
        try:
            self._lock.close()
        except OSError:
            pass

    def _size(self) -> int:
        return os.fstat(self._file.fileno()).st_size

    async def finish(self, *, told: bool) -> None:
        """Close the file, upload it and set the status. Raises only a
        cancel of this task.

        ``told``: the person was told that the call is recorded
        (:func:`recording_told`). False deletes the audio: nothing is
        uploaded, and the call reads ``erased``."""
        try:
            size = self._size()
        except (OSError, ValueError):
            size = 0
        # This runs in finally blocks after an earlier cancel: only a cancel
        # sent during the steps below (cancelling() goes up) is for this task.
        cancels = asyncio.current_task().cancelling()
        try:
            await asyncio.wait_for(self._finish(told), timeout=_finish_deadline(size))
        except BaseException as exc:
            logger.warning(
                "recording finish failed for call_id=%s; marking it failed",
                self.call_id,
                exc_info=True,
            )
            # The deadline can hit after _mark_ready committed: keep that file.
            # Otherwise delete the upload first: if the process dies before
            # "failed" is written, the API's stale recording sweep finds the
            # row and deletes the object.
            # An unreadable status may be "ready": leave the row to the
            # stale recording sweep, which never touches a ready one.
            status = await _status(self.call_id)
            if status not in (None, "ready") and await self._delete_upload():
                await _set_status(self.call_id, "failed")
            if (
                isinstance(exc, asyncio.CancelledError)
                and asyncio.current_task().cancelling() > cancels
            ):
                raise
        finally:
            self._remove_file()

    async def _delete_upload(self) -> bool:
        """A failed recording keeps no audio: an upload still running after
        the deadline lands later, so wait for it (bounded) and delete it.

        False when the upload or the delete did not finish: the row then
        keeps its status and the API's stale recording sweep deletes the
        object."""
        if self._upload is None:
            return True
        # finish() calls this after its own cancel: only a cancel sent during
        # the wait below (cancelling() goes up) is for this task.
        cancels = asyncio.current_task().cancelling()
        try:
            await asyncio.wait_for(
                asyncio.shield(self._upload), timeout=UPLOAD_GRACE_SECONDS
            )
        except asyncio.CancelledError:
            # This task was cancelled: stop here, and the stale recording
            # sweep deletes the object.
            if asyncio.current_task().cancelling() > cancels:
                raise
        except Exception:
            pass  # A failed upload left nothing.
        if not self._upload.done():
            # Still uploading: a delete now would run before the object lands
            # and leave its audio. Keep the status for the stale recording
            # sweep, which deletes it later.
            logger.warning(
                "recording upload still running for call_id=%s; the stale "
                "recording sweep deletes it",
                self.call_id,
            )
            return False
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    recording_storage().delete_object,
                    Bucket=settings.s3_bucket,
                    Key=self.key,
                ),
                timeout=DELETE_SECONDS,
            )
            return True
        except Exception:
            logger.warning(
                "failed recording upload not deleted yet for call_id=%s; the "
                "stale recording sweep deletes it",
                self.call_id,
                exc_info=True,
            )
            return False

    async def _finish(self, told: bool) -> None:
        await self._close_capture()
        await asyncio.to_thread(self._encoder.join, 10)
        if self._encoder.is_alive():
            raise TimeoutError("recording encoder did not finish")
        if not told:
            # finish() deletes the file, whether or not this write succeeds.
            # A row left "recording" is closed by the stale recording sweep.
            logger.info(
                "call_id=%s ended before the recording notice: audio deleted",
                self.call_id,
            )
            await _set_status(
                self.call_id, "erased", raise_errors=True, recording_told=False
            )
            return
        samples = self._out["samples"]
        # No track at all: the file is only the clock's silence.
        if samples == 0 or self._size() == 0 or not self._speakers:
            await _set_status(self.call_id, "failed")
            return
        partial = bool(self._dropped or self._out["error"] or self._limited)
        if self._dropped:
            logger.warning(
                "recording dropped %s blocks of %s ms for call_id=%s",
                self._dropped,
                BLOCK_MS,
                self.call_id,
            )
        # A database error raises here, so finish() marks the call failed
        # instead of leaving it "recording".
        if not await _set_status(self.call_id, "processing", raise_errors=True):
            return  # Erased or given up meanwhile: upload nothing.
        self._file.seek(0)
        self._upload = asyncio.ensure_future(
            asyncio.to_thread(
                recording_storage().upload_fileobj,
                self._file,
                settings.s3_bucket,
                self.key,
                ExtraArgs={"ContentType": "audio/ogg"},
            )
        )
        # Shielded: a finish deadline must not cancel this future. The
        # thread keeps uploading anyway, and _delete_upload must wait for it
        # before deleting, or the late upload lands after the delete.
        await asyncio.shield(self._upload)
        await _mark_ready(
            self.call_id,
            self.key,
            samples * 1000 // SAMPLE_RATE,
            self._started_at,
            partial,
            [activity.result() for activity in self._speakers.values()],
            _waveform(self._out.get("levels", (bytearray(),))),
        )


async def _set_status(
    call_id: UUID, status: str, raise_errors: bool = False, **values
) -> bool:
    """Write a status (and ``values`` with it) the transition guard allows. False when it refused."""
    try:
        async with session_scope() as db:
            await recording_state(db, call_id, recording_status=status, **values)
            call = await db.get(Call, call_id, populate_existing=True)
            await db.commit()
            return call is not None and call.recording_status == status
    except Exception:
        if raise_errors:
            raise
        logger.warning(
            "recording status %s failed for call_id=%s", status, call_id, exc_info=True
        )
        return False


async def _give_up(call_id: UUID) -> None:
    """Mark a recording that was requested or started as not recorded.

    Never touches another status: a call that records nothing keeps
    ``disabled``. Waits on the row lock, so a claim still committing lands
    first and is then given up."""
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id, with_for_update=True)
            if call is not None and call.recording_status in {
                "requested",
                "recording",
            }:
                await recording_state(db, call_id, recording_status="unavailable")
            await db.commit()
    except Exception:
        logger.warning(
            "recording give-up failed for call_id=%s", call_id, exc_info=True
        )


async def _status(call_id: UUID) -> str | None:
    """The call's recording status, or None when it cannot be read."""
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id)
            return call.recording_status if call is not None else None
    except Exception:
        logger.warning(
            "recording status read failed for call_id=%s", call_id, exc_info=True
        )
        return None


def _new_mixer() -> rtc.AudioMixer:
    return rtc.AudioMixer(
        SAMPLE_RATE,
        2,
        blocksize=SAMPLE_RATE * BLOCK_MS // 1000,
        stream_timeout_ms=MIXER_WAIT_MS,
        capacity=ENCODE_QUEUE_BLOCKS,
    )


async def _mark_ready(
    call_id: UUID,
    key: str,
    duration_ms: int,
    started_at: float,
    partial: bool,
    speakers: list[dict],
    waveform: list[list[int]],
) -> None:
    """Link the uploaded file. If the recording was erased meanwhile, delete it."""
    async with session_scope() as db:
        # The lock orders this against delete_recording, which locks too.
        call = await db.get(Call, call_id, with_for_update=True)
        status = call.recording_status if call is not None else None
        if status != "processing":
            await db.commit()
            # Erased (or given up) after the upload started: keep no audio.
            await asyncio.to_thread(
                recording_storage().delete_object, Bucket=settings.s3_bucket, Key=key
            )
            return
        await link_recording(db, call_id, key, duration_ms)
        await recording_state(
            db,
            call_id,
            recording_status="ready",
            recording_started_at=started_at,
            recording_partial=partial,
            recording_channels=CHANNELS,
            recording_speakers=speakers,
            recording_waveform=waveform,
        )
        await db.commit()


async def start_recording(call_id: UUID, room_name: str, lkapi) -> None:
    """One Egress per call. Never retry a full quota or ambiguous start."""
    info: api.EgressInfo | None = None
    try:
        key = await _claim_recording(call_id, "starting")
        if key is None:
            return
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
