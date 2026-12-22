"""Leave a voicemail on a call Hail placed, or hang up on it.

The agent's own model decides from its instructions (``reached_voicemail``,
in core's agent tools). This module does the timing. A voicemail box records
after a tone, and a tone is never transcribed (and voice activity detection
ignores it), so no turn ever follows it: the agent would wait in silence
until the box hangs up. Instead, once the model chose to leave a message,
the handle presses the key a menu named for it, listens to the other side's
audio for the tone and its end, says the AI notice when nothing has been
said yet, and asks the agent for the message in a turn of its own, with
no tools: a reply after a tool can skip straight to end_call and leave the
box empty. Then it hangs up.
https://docs.livekit.io/telephony/features/answering-machine-detection/
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID

import numpy as np
from hailhq.core.agent_tools.send_dtmf import DIGIT_DELAY_SECONDS
from hailhq.core.prompts import voicemail_recording_note
from hailhq.voicebot.handover_watch import contact_audio
from hailhq.voicebot.pickup import SAMPLE_RATE
from livekit import rtc

logger = logging.getLogger("hailhq.voicebot")

# A voicemail tone is one pure frequency held steady; speech spreads its
# energy over harmonics and moves its pitch. Each 40 ms window (25 Hz FFT
# bins) counts as tone when it is louder than line noise and nearly all its
# energy sits within two bins of its strongest frequency (a Hann window
# spreads a pure tone over about that many). Voiced speech reaches that share
# for a window or two at most, and a two-frequency DTMF key echo never does.
TONE_WINDOW_SAMPLES = SAMPLE_RATE * 40 // 1000
TONE_MIN_RMS = 200.0  # int16 samples, about -44 dBFS
TONE_PEAK_SHARE = 0.95
# Voicemail beeps sit from about 400 Hz up; below this is hum or offset.
TONE_MIN_HZ = 300.0
# The shortest tone that counts, at one frequency (boxes play 0.3 to 1 s).
MIN_TONE_SECONDS = 0.2
# With no tone and no speech for this long, the box records without one:
# speak. A box that answered at once still plays its tone within about 2 s
# of the key.
NO_TONE_SECONDS = 4.0
# A line that keeps talking and never plays a tone: speak anyway after this,
# so the wait always ends.
MAX_WAIT_SECONDS = 30.0


def tone_bin(samples: np.ndarray) -> int | None:
    """The FFT bin of the pure tone in one window of 16-bit samples, or None
    when the window is not a tone."""
    x = samples.astype(np.float64)
    if x.size == 0:
        return None
    # A DC offset or mains hum is not a tone: only the AC part counts, and
    # only peaks in the band where boxes beep.
    x = x - x.mean()
    if np.sqrt(np.mean(x * x)) < TONE_MIN_RMS:
        return None
    power = np.abs(np.fft.rfft(x * np.hanning(x.size))) ** 2
    peak = int(power.argmax())
    if peak * SAMPLE_RATE / x.size < TONE_MIN_HZ:
        return None
    share = power[max(peak - 2, 0) : peak + 3].sum() / power.sum()
    return peak if share >= TONE_PEAK_SHARE else None


async def wait_for_tone(
    frames: AsyncIterator[np.ndarray],
    speaking: Callable[[], bool],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Read the other side's audio until a tone has played and stopped
    (True). False when the box stays silent and plays no tone for
    ``NO_TONE_SECONDS`` (speech restarts that count), after
    ``MAX_WAIT_SECONDS`` in all, or when the audio ends."""
    start = quiet_since = clock()
    window_seconds = TONE_WINDOW_SAMPLES / SAMPLE_RATE
    pending = np.zeros(0, dtype=np.int16)
    tone_seconds = 0.0
    tone_at: int | None = None
    async for chunk in frames:
        pending = np.concatenate((pending, chunk))
        while pending.size >= TONE_WINDOW_SAMPLES:
            window = pending[:TONE_WINDOW_SAMPLES]
            pending = pending[TONE_WINDOW_SAMPLES:]
            peak = tone_bin(window)
            if peak is not None and (tone_at is None or abs(peak - tone_at) <= 1):
                tone_seconds += window_seconds
                tone_at = peak if tone_at is None else tone_at
                continue
            if tone_seconds >= MIN_TONE_SECONDS:
                return True
            # Not a tone, or another frequency: a new run starts here.
            tone_seconds = window_seconds if peak is not None else 0.0
            tone_at = peak
        now = clock()
        if speaking() or tone_seconds:
            quiet_since = now
        if now - quiet_since >= NO_TONE_SECONDS or now - start >= MAX_WAIT_SECONDS:
            return False
    # The audio ended (the line closed), perhaps in the middle of a tone.
    return tone_seconds >= MIN_TONE_SECONDS


async def track_frames(room: rtc.Room, identity: str) -> AsyncIterator[np.ndarray]:
    """The participant's audio as 16 kHz mono int16 chunks (20 ms each)."""
    stream = await contact_audio(room, identity)
    if stream is None:
        return
    try:
        async for event in stream:
            yield np.frombuffer(event.frame.data, dtype=np.int16)
    finally:
        await stream.aclose()


class Voicemail:
    """The ``voicemail`` handle of a call Hail placed (``ToolContext``).

    ``decided`` turns True once the model chose. ``waiting`` is True from a
    voicemail verdict until the box records: the agent stays silent and
    answers no turn (``SpeechSanitizingAgent``). ``introduced`` is set once
    the call's opening was said, so the AI notice is not said twice.
    """

    def __init__(
        self,
        *,
        call_id: UUID,
        speaking: Callable[[], bool],
        audio: Callable[[], AsyncIterator[np.ndarray]],
        send_dtmf: Callable[[str], Awaitable[None]],
        leave_menu: Callable[[], Awaitable[None]],
        say: Callable[[str], Awaitable[None]],
        notice: Callable[[], str | None],
        speak_message: Callable[[str], Awaitable[None]],
        hang_up: Callable[[], Awaitable[None]],
        mark_left: Callable[[], None],
        end_call: Callable[[], Awaitable[None]],
    ) -> None:
        self.call_id = call_id
        self._speaking = speaking
        self._audio = audio
        self._send_dtmf = send_dtmf
        self._leave_menu = leave_menu
        self._say = say
        self._notice = notice
        self._speak_message = speak_message
        self._hang_up = hang_up
        self._mark_left = mark_left
        self._end_call = end_call
        self.decided = False
        self.waiting = False
        self.introduced = False
        self._watch: asyncio.Task[bool] | None = None

    def watch(self) -> None:
        """Start listening for the tone now, at the voicemail verdict: the
        box can play its tone while the model decides. A key pressed later
        starts a new watch, since its tone follows the key."""
        if self._watch is None:
            self._watch = asyncio.create_task(
                wait_for_tone(self._audio(), self._speaking)
            )

    def stop_watch(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            self._watch = None

    async def __call__(self, leave: bool, key: str | None) -> None:
        """Always None: the tool gets no reply turn. The message is its own
        turn, and the call ends after it."""
        if self.decided:
            # A second choice for the same box: the first one stands.
            return
        self.decided = True
        # A person heard the agent before the box: the call was answered.
        answered = self.introduced
        # Silent until the box records, or until the call ends.
        self.waiting = True
        if not leave:
            logger.info("call_id=%s voicemail reached, no message", self.call_id)
            self.stop_watch()
            await self._finish(answered)
            return
        try:
            notice = await self._wait_to_record(key)
        except Exception:
            # The line closed or the audio failed: end the call, never a
            # reply turn with every tool on a mailbox.
            logger.exception("call_id=%s voicemail wait failed", self.call_id)
            self.stop_watch()
            await self._finish(answered)
            return
        self.stop_watch()
        # The box records: the notice and the message must be heard.
        self.waiting = False
        try:
            if notice:
                await self._say(notice)
            logger.info(
                "call_id=%s voicemail recording, leaving a message", self.call_id
            )
            await self._speak_message(voicemail_recording_note(introduced=bool(notice)))
        except Exception:
            logger.exception("call_id=%s voicemail message failed", self.call_id)
            self.waiting = True
            await self._finish(answered)
            return
        # Only a message that was spoken counts as left.
        self._mark_left()
        await self._end_call()

    async def _finish(self, answered: bool) -> None:
        """End a call that left no message. One a person answered before
        the box ends as a call that reached voicemail; one only a machine
        answered counts as not answered."""
        if answered:
            self._mark_left()
            await self._end_call()
        else:
            await self._hang_up()

    async def _wait_to_record(self, key: str | None) -> str | None:
        """Press the key, wait for the tone, and return the AI notice to say
        first (None when the call already said it)."""
        # Recorded prompts are no longer a phone menu to classify: a "leave
        # your message after the tone" would hang up.
        await self._leave_menu()
        if key:
            # Listen before the key: the tone can follow it within a second.
            self.stop_watch()
        self.watch()
        assert self._watch is not None
        if key:
            logger.info("call_id=%s voicemail key %r", self.call_id, key)
            for index, digit in enumerate(key):
                if index:
                    await asyncio.sleep(DIGIT_DELAY_SECONDS)
                await self._send_dtmf(digit)
        try:
            # The audio may never arrive (a track not published, frames that
            # stop): the bound holds without it.
            heard_tone = await asyncio.wait_for(
                asyncio.shield(self._watch), MAX_WAIT_SECONDS
            )
        except TimeoutError:
            heard_tone = False
        logger.info(
            "call_id=%s voicemail %s",
            self.call_id,
            "tone ended" if heard_tone else "recording without a tone",
        )
        notice = None if self.introduced else self._notice()
        self.introduced = True
        return notice


__all__ = ["Voicemail", "tone_bin", "track_frames", "wait_for_tone"]
