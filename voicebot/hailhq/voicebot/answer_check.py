"""The answer check of a call flow ring: is a person on the leg that
picked up, not a voicemail box?

A ring step dials each target into its own room
(:mod:`hailhq.voicebot.ring_room`; docs/operations/call-flows.md, "Holding
two lines apart"): the target hears only its own prompt, the caller hears
only ringback, and two targets never hear each other. The one that passes
is moved into the caller's room.

* ``press_1``: the target hears "Call from <caller>. Press 1 to take it."
  (twice at most) and must press 1 within ``ANSWER_KEY_SECONDS`` of the end
  of the first prompt.
* ``detect``: the outbound greeting classifier listens to the target's
  greeting. Refused by the API until it is measured
  (``hailhq.core.call_flows.DETECT_ENABLED``).
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import logging
import math
import time
from collections.abc import AsyncIterator
from typing import Any, Literal
from uuid import UUID

from hailhq.core.call_flows import (
    ANSWER_KEY_SECONDS,
    ANSWER_PICKUP_SECONDS,
    ANSWER_PROMPT_SECONDS,
)
from hailhq.voicebot.amd import (
    GREETING_CLASSIFICATION_PROMPT,
    MACHINE_HANGUP_CATEGORIES,
    MACHINE_IVR_CATEGORY,
    build_leg_classifier,
)
from hailhq.voicebot.handover_watch import contact_speaks
from hailhq.voicebot.pickup import PickupAudio, transcribe_and_classify
from hailhq.voicebot.pipeline import build_tts
from hailhq.voicebot.spoken_lines import say_caller, spoken_lines
from livekit import rtc

logger = logging.getLogger("hailhq.voicebot")

# How many times a target hears the prompt at most.
PROMPT_TIMES = 2
# How long synthesizing the prompt may take.
PROMPT_TTS_SECONDS = 6.0
# How much of the target's greeting ``detect`` listens to.
DETECT_LISTEN_SECONDS = 6.0
# How long the recording notice to a person found by ``detect`` may take.
NOTICE_SECONDS = 6.0
# Ringback the caller hears while the targets ring: 440 + 480 Hz, 2 s on,
# 4 s off (the North American ring cadence, understood everywhere).
RINGBACK_HZ = (440, 480)
RINGBACK_ON_SECONDS = 2.0
RINGBACK_PERIOD_SECONDS = 6.0
RINGBACK_AMPLITUDE = 6000
# How long taking the ringback track out of the room may take: its tone is
# over before that.
RINGBACK_STOP_SECONDS = 2.0
SAMPLE_RATE = 48000
FRAME_MS = 20

Verdict = Literal["person", "machine", "no_verdict"]


def ringback_samples(start: int, count: int) -> array.array:
    """``count`` 16-bit samples of ringback from sample ``start``."""
    on = int(RINGBACK_ON_SECONDS * SAMPLE_RATE)
    period = int(RINGBACK_PERIOD_SECONDS * SAMPLE_RATE)
    out = array.array("h", [0] * count)
    for i in range(count):
        n = start + i
        if n % period >= on:
            continue
        t = n / SAMPLE_RATE
        value = sum(math.sin(2 * math.pi * hz * t) for hz in RINGBACK_HZ)
        out[i] = int(RINGBACK_AMPLITUDE * value / len(RINGBACK_HZ))
    return out


async def synthesize(text: str, language: str | None) -> list[rtc.AudioFrame]:
    """``text`` in Hail's house voice for ``language``, as audio frames.
    Raises on a provider error or after ``PROMPT_TTS_SECONDS``."""
    tts = build_tts(language=language)
    frames: list[rtc.AudioFrame] = []
    try:
        async with asyncio.timeout(PROMPT_TTS_SECONDS):
            async with tts.synthesize(text) as stream:
                async for audio in stream:
                    frames.append(audio.frame)
    finally:
        try:
            await tts.aclose()
        except Exception:
            logger.warning("prompt voice did not close")
    return frames


@contextlib.asynccontextmanager
async def answer_track(ctx: Any, call_id: UUID) -> AsyncIterator[None]:
    """Answer the caller's leg: publish a silent audio track while inside.

    LiveKit answers an inbound call only once another participant in the
    room publishes an audio track (the caller's leg goes ``active`` when it
    subscribes to one). A flow that rings first publishes nothing before it
    waits for the answer, and a ring dials only once the call is answered:
    without this track that call is never answered. Best effort: a refused
    publish leaves the wait to its own limits."""
    source = rtc.AudioSource(SAMPLE_RATE, 1)
    track = rtc.LocalAudioTrack.create_audio_track("answer", source)
    options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    sid: str | None = None
    try:
        publication = await ctx.room.local_participant.publish_track(track, options)
        sid = publication.sid
    except Exception:
        logger.warning("call_id=%s could not publish the answer track", call_id)
    try:
        yield
    finally:
        if sid is not None:
            try:
                await ctx.room.local_participant.unpublish_track(sid)
            except Exception:
                logger.warning("call_id=%s could not unpublish a track", call_id)
        with contextlib.suppress(Exception):
            await source.aclose()


class LegAudio:
    """The voicebot's audio for one ring: the prompt voice, made once for
    every leg, and the ringback the caller hears in the caller's room.

    Each leg hears its prompt in its own ring room
    (:class:`hailhq.voicebot.ring_room.RingRoom`), so nothing here is kept
    from anyone: the caller's room holds no leg until it passed the check.
    """

    def __init__(self, ctx: Any, call_id: UUID) -> None:
        self.ctx = ctx
        self.call_id = call_id
        self._frames: dict[tuple[str, str | None], asyncio.Task] = {}
        self._ringback: asyncio.Task | None = None
        self._ringback_sid: str | None = None
        self._ringback_source: rtc.AudioSource | None = None

    def prepare(self, text: str, language: str | None) -> None:
        """Start synthesizing ``text`` now (while the phones ring), so a
        pickup does not wait for the voice."""
        key = (text, language)
        if key not in self._frames:
            self._frames[key] = asyncio.ensure_future(synthesize(text, language))

    async def frames(self, text: str, language: str | None) -> list[rtc.AudioFrame]:
        """``text`` as audio frames; raises on a voice error."""
        self.prepare(text, language)
        return await asyncio.shield(self._frames[(text, language)])

    async def start_ringback(self) -> None:
        """Ringback in the caller's room, until ``stop_ringback``. Best
        effort: a caller who hears silence still waits."""
        if self._ringback is not None:
            if not self._ringback.done():
                return
            # The tone broke off on an audio error: a later ring step starts
            # it again.
            await self.stop_ringback()
        source = rtc.AudioSource(SAMPLE_RATE, 1)
        track = rtc.LocalAudioTrack.create_audio_track("ringback", source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        try:
            publication = await self.ctx.room.local_participant.publish_track(
                track, options
            )
        except Exception:
            logger.warning("call_id=%s no ringback track", self.call_id)
            with contextlib.suppress(Exception):
                await source.aclose()
            return
        self._ringback_sid = publication.sid
        self._ringback_source = source
        per_frame = SAMPLE_RATE * FRAME_MS // 1000

        async def _play() -> None:
            n = 0
            while True:
                frame = rtc.AudioFrame.create(SAMPLE_RATE, 1, per_frame)
                frame.data[:] = ringback_samples(n, per_frame)
                await source.capture_frame(frame)
                n += per_frame

        self._ringback = asyncio.create_task(_play(), name="flow_ringback")

    async def stop_ringback(self) -> None:
        task, self._ringback = self._ringback, None
        if task is not None:
            task.cancel()
            if self._ringback_source is not None:
                # Up to a second of tone waits in the source: drop it.
                with contextlib.suppress(Exception):
                    self._ringback_source.clear_queue()
            await asyncio.gather(task, return_exceptions=True)
        sid, self._ringback_sid = self._ringback_sid, None
        if sid is not None:
            try:
                await self.ctx.room.local_participant.unpublish_track(sid)
            except Exception:
                logger.warning("call_id=%s could not unpublish a track", self.call_id)
        source, self._ringback_source = self._ringback_source, None
        if source is not None:
            with contextlib.suppress(Exception):
                await source.aclose()

    async def aclose(self) -> None:
        await self.stop_ringback()
        for task in self._frames.values():
            task.cancel()
        self._frames.clear()


async def start_caller_ringback(ctx: Any, call_id: UUID, state: dict[str, Any]) -> None:
    """The ringback a caller hears through a whole call flow walk: from the
    first ring step until a person or an agent talks to them, also between
    two steps. One per call, in ``state["ringback"]``."""
    if "ringback" not in state:
        state["ringback"] = LegAudio(ctx, call_id)
    await state["ringback"].start_ringback()


async def stop_caller_ringback(state: dict[str, Any]) -> None:
    """End :func:`start_caller_ringback`'s ringback, if any. Never raises."""
    audio = state.pop("ringback", None)
    if audio is None:
        return
    try:
        async with asyncio.timeout(RINGBACK_STOP_SECONDS):
            await audio.aclose()
    except Exception as exc:
        logger.warning("ringback did not close (%s)", type(exc).__name__)


async def notice_to_leg(audio: Any, leg: str, language: str | None) -> None:
    """A person the ``detect`` check found hears that the call is recorded
    before they join it (``press_1`` says it inside the prompt). ``audio``
    is the leg's ring room."""
    await audio.say_to_leg(
        leg, spoken_lines(language).recording_notice, language, NOTICE_SECONDS
    )


def prompt_text(
    caller_e164: str | None,
    language: str | None,
    *,
    recording: bool,
    pbx: bool = False,
) -> tuple[str, str | None]:
    """The prompt, and the recording notice said once before it (or None)."""
    lines = spoken_lines(language)
    prompt = lines.answer_check_prompt.format(
        caller=say_caller(caller_e164, lines, pbx=pbx)
    )
    return prompt, (lines.recording_notice if recording else None)


async def wait_for_hello(room: Any, leg: str, vad: Any) -> None:
    """Return when ``leg`` starts speaking or after ``ANSWER_PICKUP_SECONDS``,
    whichever comes first. Without a ``vad``, the full wait."""
    seconds = ANSWER_PICKUP_SECONDS
    if vad is None:
        await asyncio.sleep(seconds)
        return
    try:
        await contact_speaks(room, leg, vad, seconds)
    except Exception as exc:
        # Only the start of the prompt depends on it.
        logger.warning("speech check before the prompt failed (%s)", type(exc).__name__)


async def press_1(
    room: Any,
    audio: Any,
    leg: str,
    *,
    caller_e164: str | None,
    language: str | None,
    recording: bool,
    seconds: float = ANSWER_KEY_SECONDS,
    prompt_seconds: float = ANSWER_PROMPT_SECONDS,
    pbx: bool = False,
    vad: Any = None,
) -> bool:
    """True when ``leg`` presses 1 while it hears the prompt, or within
    ``seconds`` after the first prompt ends. Called at the leg's pickup.

    The leg hears the recording notice (when ``recording``) and then the
    prompt, at most ``PROMPT_TIMES`` times, in its own ring room. The
    notice and the first prompt get at most ``prompt_seconds``: the time to
    press starts once the person heard the whole prompt, whatever its
    language and the caller's number. A key from any other participant does
    not count. The silence check does not run: the person is quiet while
    listening.

    The prompt starts when the person speaks (``vad`` hears their hello or
    any sound), or ``ANSWER_PICKUP_SECONDS`` after pickup, whichever comes
    first: a phone still on its way to the ear misses nothing."""
    pressed = asyncio.Event()
    gone = asyncio.Event()

    def _on_dtmf(event: Any) -> None:
        who = getattr(event, "participant", None)
        if getattr(who, "identity", None) == leg and event.digit == "1":
            pressed.set()

    def _on_leave(participant: Any) -> None:
        if participant.identity == leg:
            gone.set()

    room.on("sip_dtmf_received", _on_dtmf)
    room.on("participant_disconnected", _on_leave)
    prompt, notice = prompt_text(caller_e164, language, recording=recording, pbx=pbx)

    async def _speak() -> None:
        # Inside the speaker: a "1" or a hang-up during the wait counts.
        await wait_for_hello(room, leg, vad)
        heard_by = time.monotonic() + prompt_seconds
        if notice is not None:
            await audio.say_to_leg(leg, notice, language, heard_by - time.monotonic())
        await audio.say_to_leg(leg, prompt, language, heard_by - time.monotonic())
        # Heard once: the time to press starts now.
        deadline = time.monotonic() + seconds
        for _ in range(PROMPT_TIMES - 1):
            left = deadline - time.monotonic()
            if pressed.is_set() or left <= 0:
                return
            await audio.say_to_leg(leg, prompt, language, left)
        # Said twice: wait for the key until the window ends.
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))

    speaker = asyncio.ensure_future(_speak())
    key = asyncio.ensure_future(pressed.wait())
    left_room = asyncio.ensure_future(gone.wait())
    try:
        # The speaker ends at the deadline; this bounds a stuck one.
        await asyncio.wait(
            {speaker, key, left_room},
            timeout=ANSWER_PICKUP_SECONDS + prompt_seconds + seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        room.off("sip_dtmf_received", _on_dtmf)
        room.off("participant_disconnected", _on_leave)
        for task in (speaker, key, left_room):
            task.cancel()
        # The ring room logs a prompt that failed.
        await asyncio.gather(speaker, key, left_room, return_exceptions=True)
    return pressed.is_set() and not gone.is_set()


async def detect(
    room: Any,
    call_id: UUID,
    leg: str,
    *,
    org_cfgs: dict | None,
    language: str | None,
    seconds: float = DETECT_LISTEN_SECONDS,
) -> Verdict:
    """Listen to ``leg``'s greeting and classify it, as outbound calls do.

    A voicemail, a full mailbox or a phone menu is ``machine``; a person is
    ``person``; anything else (no models, nothing heard, an error) is
    ``no_verdict``, and the ring connects the leg with the silence check."""
    models = build_leg_classifier(org_cfgs, language)
    if models is None:
        return "no_verdict"
    stt, llm = models
    audio = PickupAudio(room, leg, seconds=seconds)
    try:
        audio.start()
        await asyncio.sleep(seconds)
        await audio.stop()
        frame = audio.frame()
        if frame is None:
            return "no_verdict"
        transcript, category = await transcribe_and_classify(
            frame, stt=stt, llm=llm, prompt=GREETING_CLASSIFICATION_PROMPT
        )
    except Exception as exc:
        # Provider errors can hold audio or transcripts: the type only.
        logger.warning(
            "call_id=%s answer check unavailable (%s)", call_id, type(exc).__name__
        )
        return "no_verdict"
    finally:
        await audio.aclose()
        for model in (stt, llm):
            try:
                await model.aclose()
            except Exception:
                pass
    value = getattr(category, "value", category)
    if not transcript or value is None:
        return "no_verdict"
    if value in MACHINE_HANGUP_CATEGORIES or value == MACHINE_IVR_CATEGORY:
        return "machine"
    if value == "human":
        return "person"
    return "no_verdict"


__all__ = [
    "ANSWER_KEY_SECONDS",
    "ANSWER_PROMPT_SECONDS",
    "LegAudio",
    "detect",
    "press_1",
    "prompt_text",
    "ringback_samples",
    "start_caller_ringback",
    "stop_caller_ringback",
    "synthesize",
]
