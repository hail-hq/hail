"""Leave a voicemail on a call Hail placed, or hang up on it.

The call's ``leave_voicemail`` setting decides (the agent's, or the one
call's; on by default). The agent's own model only reports the box and the
key a menu names for leaving a message (``reached_voicemail``, in core's
agent tools). This module does the timing. A voicemail box records
after a tone, and a tone is never transcribed (and voice activity detection
ignores it), so no turn ever follows it: the agent would wait in silence
until the box hangs up. Instead, with the setting on,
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
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

import numpy as np
from hailhq.core.agent_tools.send_dtmf import DIGIT_DELAY_SECONDS
from hailhq.core.prompts import voicemail_recording_note
from hailhq.voicebot.handover_watch import contact_audio
from hailhq.voicebot.pickup import SAMPLE_RATE
from livekit import rtc
from livekit.agents.voice.amd import AMDCategory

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
# Ringback repeats within about 4 s (one 1 to 2 s burst, or two short ones,
# per cycle). A tone with no other tone this long after it is a box's beep.
RING_GAP_SECONDS = 5.0
# Tones closer than this are one beep with a dropout, not two rings.
RING_MIN_GAP_SECONDS = 0.3
# After a key, how long a phone may ring before its box speaks (carriers
# forward to voicemail after about 4 to 6 rings of 6 s). The tone wait
# (MAX_WAIT_SECONDS) starts once the box speaks.
MAX_RING_SECONDS = 45.0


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
    need_prompt: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> bool | None:
    """Read the other side's audio until a tone has played and stopped
    (True). False when the box stays silent and plays no tone for
    ``NO_TONE_SECONDS`` (speech restarts that count), after
    ``MAX_WAIT_SECONDS`` in all, or when the audio ends.

    ``need_prompt`` (after a menu key, which can transfer to a phone that
    rings first): ringback is tones in bursts, one frequency or two close
    ones, with silence between. So a tone counts once the box spoke (speech
    that starts after the watch did, its "leave a message" prompt), or when
    no other tone follows it within ``RING_GAP_SECONDS`` (a box that beeps
    with no prompt). Silence counts only after a prompt. None when neither
    came."""
    start = quiet_since = clock()
    prompted = not need_prompt
    # Speech already playing when the watch starts is the menu's.
    was_speaking = need_prompt and speaking()
    ringing = False
    beep_ended_at: float | None = None
    window_seconds = TONE_WINDOW_SAMPLES / SAMPLE_RATE
    pending = np.zeros(0, dtype=np.int16)
    tone_seconds = 0.0
    tone_at: int | None = None
    async for chunk in frames:
        now_speaking = speaking()
        if now_speaking and not was_speaking and not prompted:
            # The box speaks: its tone wait starts now.
            prompted = True
            start = quiet_since = clock()
        was_speaking = now_speaking
        pending = np.concatenate((pending, chunk))
        while pending.size >= TONE_WINDOW_SAMPLES:
            window = pending[:TONE_WINDOW_SAMPLES]
            pending = pending[TONE_WINDOW_SAMPLES:]
            peak = tone_bin(window)
            if peak is not None and (tone_at is None or abs(peak - tone_at) <= 1):
                if (
                    tone_seconds == 0.0
                    and beep_ended_at is not None
                    and clock() - beep_ended_at >= RING_MIN_GAP_SECONDS
                ):
                    # Another tone soon after the last one: ringing.
                    ringing, beep_ended_at = True, None
                tone_seconds += window_seconds
                tone_at = peak if tone_at is None else tone_at
                continue
            if tone_seconds >= MIN_TONE_SECONDS:
                if prompted:
                    return True
                if not ringing:
                    # A beep, unless another tone follows soon.
                    beep_ended_at = clock()
            elif (
                peak is not None
                and beep_ended_at is not None
                and clock() - beep_ended_at >= RING_MIN_GAP_SECONDS
            ):
                ringing, beep_ended_at = True, None
            # Not a tone, or another frequency: a new run starts here.
            tone_seconds = window_seconds if peak is not None else 0.0
            tone_at = peak
        now = clock()
        if (
            beep_ended_at is not None
            and not prompted
            and now - beep_ended_at >= RING_GAP_SECONDS
        ):
            return True
        if speaking() or tone_seconds or not prompted:
            quiet_since = now
        if prompted and now - start >= MAX_WAIT_SECONDS:
            return False
        if not prompted and now - start >= MAX_RING_SECONDS:
            return None
        if now - quiet_since >= NO_TONE_SECONDS:
            return False
    # The audio ended (the line closed), perhaps in the middle of a tone.
    if not prompted:
        return None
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


# Turns the agent answers after an unsure pickup verdict get at most this many
# person checks (one classifier request each, with the earlier turns as
# context). A short reply ("Yeah") alone stays unsure, so the check cannot
# wait for a person verdict forever: three checks that each gave a verdict,
# none of them a machine, are a back-and-forth with a person. A box greeting
# gets a box verdict within its first parts.
MAX_PERSON_CHECKS = 3


class Voicemail:
    """The ``voicemail`` handle of a call Hail placed (``ToolContext``).

    ``leave`` is the call's ``leave_voicemail`` setting: one message, or a
    hang-up. ``decided`` turns True once the model reported the box.
    ``waiting`` is True from a voicemail verdict until the box records: the agent stays silent and
    answers no turn (``SpeechSanitizingAgent``). The AI notice always
    starts the message: an opening said before the tone is not on the
    recording. ``person_spoke`` is set when a person verdict proved a person
    answered (an AMD human verdict, words the menu check took for a
    person's, or the same check on a turn the agent answered after an
    unsure pickup verdict, ``check_person``): only then does the call count
    as answered, and new words while waiting count as that person's
    (``give_back``).
    """

    def __init__(
        self,
        *,
        call_id: UUID,
        leave: bool,
        speaking: Callable[[], bool],
        audio: Callable[[], AsyncIterator[np.ndarray]],
        send_dtmf: Callable[[str], Awaitable[None]],
        leave_menu: Callable[[], Awaitable[None]],
        say: Callable[[str], Awaitable[None]],
        notice: Callable[[], Awaitable[str | None]],
        speak_message: Callable[[str], Awaitable[None]],
        hang_up: Callable[[], Awaitable[None]],
        mark_left: Callable[[], None],
        end_call: Callable[[], Awaitable[None]],
        is_person: Callable[[str], Awaitable[bool]] | None = None,
        check_turn: Callable[[str, str], Awaitable[AMDCategory | None]] | None = None,
    ) -> None:
        self.call_id = call_id
        self.leave = leave
        # The phone menu's person-or-box check (one model request), for
        # words heard while waiting for the tone. None keeps every turn.
        self._is_person = is_person
        # The same classifier for a turn the agent answered, with the earlier
        # turns: its verdict, or None when it gave none. None: no checks.
        self._check_turn = check_turn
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
        # Set at call end (``aclose``): nothing more starts or is written.
        self._closed = False
        # The replies (speech handles) whose model output holds a
        # reached_voicemail call, marked as it streams, before any tool of
        # the reply runs (``SpeechSanitizingAgent.llm_node``).
        self.reported_in: weakref.WeakSet[Any] = weakref.WeakSet()
        self.waiting = False
        self.person_spoke = False
        # The person check of an answered turn (``check_person``), if one runs.
        self._person_check: asyncio.Task[None] | None = None
        # The answered turns heard so far, the checks run, and whether each
        # check said unsure (a verdict, but no person and no machine).
        self._heard: list[str] = []
        self._checks = 0
        self._all_unsure = True
        self._watch: asyncio.Task[bool | None] | None = None
        # Set when a person turned out to be on the line (``give_back``).
        self._given_back = asyncio.Event()
        self._may_give_back = False

    def watch(self, need_prompt: bool = False) -> None:
        """Start listening for the tone now, at the voicemail verdict: the
        box can play its tone while the model decides. A key pressed later
        starts a new watch, since its tone follows the key and the box's
        prompt (``need_prompt``). Nothing once the call ended."""
        if self._watch is None and not self._closed:
            self._watch = asyncio.create_task(
                wait_for_tone(self._audio(), self._speaking, need_prompt=need_prompt)
            )

    def may_give_back(self) -> bool:
        """True while words could be a person's: the agent waits for a
        tone, a person already spoke with it, and no key was pressed."""
        return self.waiting and self.decided and self._may_give_back

    def check_person(self, text: str) -> None:
        """A turn the agent answers while no person verdict exists yet (an
        unsure or failed pickup verdict). The phone menu's classifier runs
        on its words, with the earlier turns, in the background, so a real
        conversation counts as answered if a voicemail box takes the call
        later, and a box greeting stays a box's. One check at a time (a
        turn heard meanwhile joins the next check's context), at most
        ``MAX_PERSON_CHECKS``, none once a person is proven or the box was
        reported."""
        check = self._check_turn
        text = text.strip()
        if (
            self.person_spoke
            or self.decided
            or self.waiting
            or check is None
            or not text
            or self._checks >= MAX_PERSON_CHECKS
        ):
            return
        earlier = "\n".join(self._heard)
        self._heard.append(text)
        if self._person_check is not None and not self._person_check.done():
            return
        self._checks += 1
        self._person_check = asyncio.create_task(
            self._check_person(check, text, earlier)
        )

    async def _check_person(
        self,
        check: Callable[[str, str], Awaitable[AMDCategory | None]],
        text: str,
        earlier: str,
    ) -> None:
        try:
            category = await check(text, earlier)
        except Exception:
            logger.exception("call_id=%s person check failed", self.call_id)
            category = None
        if category == AMDCategory.HUMAN:
            logger.info("call_id=%s a person is on the line", self.call_id)
            self.person_spoke = True
            return
        if category != AMDCategory.UNCERTAIN:
            # A machine, or no verdict at all: never a back-and-forth.
            self._all_unsure = False
        if self._checks >= MAX_PERSON_CHECKS and self._all_unsure:
            logger.info(
                "call_id=%s a back-and-forth with no machine verdict: a person",
                self.call_id,
            )
            self.person_spoke = True

    async def aclose(self) -> None:
        """Stop what runs in the background (at call end, before the
        classifier closes). A report waiting on the check stops with it,
        and writes no outcome over the one the call end records."""
        self._closed = True
        self.stop_watch()
        task = self._person_check
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def give_back(self, text: str) -> bool:
        """A turn arrived while the agent waits for a tone. When a person
        already spoke with the agent and no key was pressed, the words are
        either the box's greeting, which can come in parts, or a person
        who answered after all. The phone menu's check tells them apart.
        A person: stop waiting and let the agent answer them (True), and
        let it report a box again if one does pick up. A box, no verdict, or a
        failed check: keep waiting for the tone (False)."""
        if not self.may_give_back() or self._is_person is None:
            return False
        try:
            person = await self._is_person(text)
        except Exception:
            logger.exception("call_id=%s voicemail: person check failed", self.call_id)
            return False
        # The tone can come while the check runs: then the box records.
        if not (person and self.may_give_back()):
            return False
        logger.info("call_id=%s voicemail: a person spoke, answering", self.call_id)
        self._given_back.set()
        self.stop_watch()
        self.waiting = False
        self.decided = False
        self._may_give_back = False
        return True

    def stop_watch(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            self._watch = None

    async def __call__(self, key: str | None) -> None:
        """A voicemail box answered, with the key a menu named for leaving a
        message, if any. Always None: the tool gets no reply turn. The
        message is its own turn, and the call ends after it."""
        if self.decided:
            # A second report of the same box: the first one stands.
            return
        self.decided = True
        # Silent until the box records, or until the call ends.
        self.waiting = True
        if self.leave:
            # Listen for the tone now: the person check below can take
            # seconds, and the box can play its tone meanwhile.
            self.watch()
        if self._person_check is not None and not self._person_check.done():
            # The last turn's person check still runs: its verdict counts
            # (bounded by the check's own timeouts). Not ``await`` on the
            # task: a cancel of this call (the line closed) must stop here.
            await asyncio.wait({self._person_check})
        if self._closed or (
            self._person_check is not None and self._person_check.cancelled()
        ):
            # The call ended during the check: no hang-up, no tone watch,
            # no outcome.
            self.stop_watch()
            return
        # Only a person verdict proves a person answered before the box. A
        # count of turns does not: a box greeting can come in two parts.
        answered = self.person_spoke
        if not self.leave:
            logger.info("call_id=%s voicemail reached, set to no message", self.call_id)
            self.stop_watch()
            await self._finish(answered)
            return
        self._given_back.clear()
        self._may_give_back = self.person_spoke and not key
        try:
            notice = await self._wait_to_record(key)
        except _GivenBack:
            # A watch started after the give-back must not outlive it.
            self.stop_watch()
            return
        except _NoMailbox:
            logger.info(
                "call_id=%s voicemail: no mailbox prompt after the key",
                self.call_id,
            )
            self.stop_watch()
            await self._finish(answered)
            return
        except Exception:
            # The line closed or the audio failed: end the call, never a
            # reply turn with every tool on a mailbox.
            logger.exception("call_id=%s voicemail wait failed", self.call_id)
            self.stop_watch()
            await self._finish(answered)
            return
        self.stop_watch()
        # The box records: the notice and the message must be heard.
        self._may_give_back = False
        self.waiting = False
        noticed = False
        try:
            if notice:
                await self._say(notice)
                noticed = True
            logger.info(
                "call_id=%s voicemail recording, leaving a message", self.call_id
            )
            await self._speak_message(voicemail_recording_note(introduced=bool(notice)))
        except Exception:
            logger.exception("call_id=%s voicemail message cut", self.call_id)
            self.waiting = True
            if not noticed:
                # Nothing reached the recording: no message was left.
                await self._finish(answered)
                return
            # The notice is on the recording (a box that ends its recording
            # mid-message also stops the playout): counted as left.
        self._mark_left()
        await self._end_call()

    def took_over(self, reply: Any) -> bool:
        """True once the model reported the box, or when ``reply`` (a speech
        handle) holds the report: Hail then leaves the message (or hangs up)
        and ends the call itself, so nothing else of that reply runs."""
        return self.decided or (reply is not None and reply in self.reported_in)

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
        first (None when the call has none)."""
        # Recorded prompts are no longer a phone menu to classify: a "leave
        # your message after the tone" would hang up.
        await self._leave_menu()
        if key:
            # Listen before the key: the tone can follow it within a second.
            self.stop_watch()
        if self._given_back.is_set():
            raise _GivenBack
        self.watch(need_prompt=bool(key))
        watch = self._watch
        assert watch is not None
        if key:
            # How many keys, never which (as for send_dtmf).
            logger.info(
                "call_id=%s voicemail pressing %d key(s)", self.call_id, len(key)
            )
            for index, digit in enumerate(key):
                if index:
                    await asyncio.sleep(DIGIT_DELAY_SECONDS)
                await self._send_dtmf(digit)
        # The audio may never arrive (a track not published, frames that
        # stop): the bound holds without it.
        given_back = asyncio.ensure_future(self._given_back.wait())
        try:
            done, _ = await asyncio.wait(
                {watch, given_back},
                # A key can ring first: the box's own wait starts later.
                timeout=MAX_WAIT_SECONDS + (MAX_RING_SECONDS if key else 0.0),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            given_back.cancel()
        if self._given_back.is_set():
            raise _GivenBack
        heard_tone = watch.result() if watch in done else False
        if heard_tone is None or (key and watch not in done):
            # After a key: no prompt, or no audio to tell, means no box.
            raise _NoMailbox
        logger.info(
            "call_id=%s voicemail %s",
            self.call_id,
            "tone ended" if heard_tone else "recording without a tone",
        )
        # Always: an opening said before the tone is not on the recording,
        # and the box gives no sign of when it started recording.
        return await self._notice()


class _GivenBack(Exception):
    """A person spoke: the agent answers them instead (``give_back``)."""


class _NoMailbox(Exception):
    """No mailbox prompt after the key: ringing, no box to record."""


__all__ = ["Voicemail", "tone_bin", "track_frames", "wait_for_tone"]


async def say_whole(session: Any, text: str) -> None:
    """Say ``text`` into the recording, and raise when it was cut. Waiting
    for a line that was cut (the other side hung up, the session closed) does
    not raise by itself, and a notice that did not play in full is not on the
    recording: ``Voicemail`` then counts no message left."""
    handle = await session.say(text, allow_interruptions=False)
    if handle.interrupted:
        raise RuntimeError("the voicemail notice was cut")


def menu_key_sender(
    voicemail: Voicemail | None,
    send_key: Callable[[str], Awaitable[None]],
    reply_of: Callable[[], Any],
    call_id: Any,
) -> Callable[[str], Awaitable[None]]:
    """The key sender of the phone menu's own keypad tool. That tool is not
    one of the call's tools, so the guard that ignores every other tool once
    the box is reported never sees it. Once the box is reported, in this
    reply (``reply_of()``) or before it, the key for leaving a message is
    reached_voicemail's to press: a second press would land in the mailbox's
    own menu."""

    async def press(digit: str) -> None:
        if voicemail is not None and voicemail.took_over(reply_of()):
            logger.info(
                "call_id=%s menu key ignored: the call reached voicemail", call_id
            )
            return
        await send_key(digit)

    return press
