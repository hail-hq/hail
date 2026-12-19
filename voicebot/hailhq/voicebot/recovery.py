"""Bounded recovery when noise or a lost transcript stalls a live conversation.

After ``CHECK_SECONDS`` without progress the agent checks on the other party,
up to ``MAX_CHECKS`` times, then says goodbye and hangs up. Their words start
the count again.

VAD activity is deliberately not progress: otherwise continuous noise would
keep resetting the timer. Interim STT protects legitimate long utterances.
VAD does decide the words of the prompt: after a silent line the agent asks
whether they are still there, never to repeat something nobody said.
https://docs.livekit.io/reference/agents/events/
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from hailhq.voicebot.hold import GAP_SECONDS, MUSIC_SECONDS
from hailhq.voicebot.short_speech import VAD_SILENCE_SECONDS
from livekit.agents import AgentSession
from livekit.agents.voice import SpeechHandle

logger = logging.getLogger("hailhq.voicebot")

# Audio was heard since the agent last spoke: noise, a lost transcript, or
# words that never got a reply.
CANT_HEAR = (
    "In the conversation's language, briefly tell the caller you are having "
    "trouble hearing them and ask them to repeat. One sentence."
)
# No audio at all since the last progress.
STILL_THERE = (
    "In the conversation's language, briefly ask whether they are still "
    "there. One short sentence."
)
# Part of both goodbyes. Three dots are never spoken (``speech_text``); any
# other words would go on the recording.
NOT_TO_A_RECORDING = (
    " If a voicemail box or another recording answered, your whole answer is "
    "three dots: ... Every word you write is spoken on the call, so write no "
    "tool name and no explanation."
)
# Every check went unanswered: said right before the call ends.
NO_ANSWER_GOODBYE = (
    "You still cannot hear the other person, so the call ends right after "
    "this line. In the conversation's language, say that you cannot hear them "
    "and are ending the call, then say goodbye. One or two short sentences. "
    "Do not ask anything." + NOT_TO_A_RECORDING
)

# Quiet before each check, counted from the end of the agent's last line.
# Longer than a lost answer takes to get its own prompt (a pause before they
# speak, LOST_SPEECH_MIN_SECONDS or more of speech, the VAD's silence wait,
# then LOST_SPEECH_SECONDS), so that better-aimed prompt always comes first.
# Short enough that the line does not seem dead.
CHECK_SECONDS = 8.0
# One check is easy to miss on a bad line. After three, nobody is there or
# the line does not work, and waiting on only costs call time.
MAX_CHECKS = 3
# Without interim words, a long answer looks like noise until its final
# transcript: audio was heard, so wait this long before a check talks over it.
NO_INTERIM_CHECK_SECONDS = 20.0
# Audio that may still turn out to be hold music (hold.Hold judges it after
# MUSIC_SECONDS, or GAP_SECONDS after it ends, on a one-second timer) puts a
# check off this long, so the agent does not talk over music the hold is about
# to wait out.
MUSIC_CHECK_SECONDS = MUSIC_SECONDS + GAP_SECONDS + 1.0
# The most a goodbye may take, from asking the model to the end of playout.
# A model or voice that fails must not keep the call open.
GOODBYE_SECONDS = 10.0


# The other party spoke and stopped, and no words came back from
# speech-to-text: the answer was lost. Ask them to repeat after this pause
# instead of waiting out the full stall timeout in silence. Final words
# normally arrive within about 1.5 s of the end of speech.
LOST_SPEECH_SECONDS = 4.0
# Speech shorter than this is a cough, a breath or a thinking "hmm", not a
# lost answer. Measured
# without the silence VAD waits before it reports the end of speech, and from
# when the agent stopped talking. Wordless audio as long as hold music
# (hold.MUSIC_SECONDS) is not an answer either.
LOST_SPEECH_MIN_SECONDS = 1.0


async def finish_goodbye(goodbye: SpeechHandle, call_id: UUID | None) -> bool:
    """Wait until ``goodbye`` has played, at most ``GOODBYE_SECONDS``. True
    when the other party's words stopped it. It never raises for a goodbye
    that failed: the call ends anyway. A goodbye nobody waits for any more
    (too slow, or the wait was cancelled because the other party spoke) is
    dropped."""
    try:
        async with asyncio.timeout(GOODBYE_SECONDS):
            await goodbye.wait_for_playout()
        return goodbye.interrupted
    except TimeoutError:
        logger.warning("call_id=%s goodbye took too long", call_id)
        return False
    finally:
        if not goodbye.done():
            goodbye.interrupt(force=True)


class ConversationRecovery:
    def __init__(
        self,
        session: AgentSession,
        *,
        on_exhausted: Callable[[], Awaitable[None]],
        can_recover: Callable[[], bool],
        is_person: Callable[[], bool] = lambda: True,
        is_ringing: Callable[[], bool] = lambda: False,
        call_id: UUID | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self._on_exhausted = on_exhausted
        self._can_recover = can_recover
        # A phone menu is not a person: its tones are never a lost answer, and
        # its pauses get no check.
        self._is_person = is_person
        # A handover contact's phone rings: the caller hears it ring and
        # waits, so their silence gets no check.
        self._is_ringing = is_ringing
        # Without interim words, a long answer has no words until its final
        # transcript, which can come after the lost-answer wait: only
        # NO_INTERIM_CHECK_SECONDS applies then.
        stt = getattr(session, "stt", None)
        self._interim_words = bool(
            getattr(getattr(stt, "capabilities", None), "interim_results", True)
        )
        self._clock = clock
        self._call_id = call_id
        self._last_progress = clock()
        # Checks since their last words.
        self._checks = 0
        # When their last words came, interim or final.
        self._words_at = -math.inf
        # Someone was heard, without words, while the goodbye was said: the
        # call stayed open for one more check. Once, until words come through.
        self._spared = False
        # The goodbye, while it is being said.
        self._goodbye: SpeechHandle | None = None
        # The stretch of audio from the other party: bursts less than
        # GAP_SECONDS apart are one, as in hold.Hold.
        self._audio_on = False
        self._audio_started = -math.inf
        self._audio_ended = -math.inf
        # Any audio from the other party since the last progress.
        self._heard = False
        self._finished = False
        self._task: asyncio.Task | None = None
        # Lost speech: when the current speech started, whether it gave any
        # words, when speech without words ended, and whether the agent
        # already asked them to repeat it.
        self._speech_started: float | None = None
        self._speech_worded = False
        # When the agent last stopped talking, and whether the other party
        # already spoke since: only the first speech after the agent's turn
        # can be the answer to it.
        self._agent_stopped: float | None = None
        self._answered = False
        self._lost_speech_ended: float | None = None
        self._lost_asked = False

        @session.on("user_state_changed")
        def on_user_state(event) -> None:
            self._track_audio(event.new_state == "speaking")
            if event.new_state == "speaking":
                self._heard = True
                # They are speaking again: never ask over them.
                self._lost_speech_ended = None
                if self._speech_started is None:
                    self._speech_started = clock()
                    self._speech_worded = False
            elif self._speech_started is not None:
                started = self._speech_started
                self._speech_started = None
                first = not self._answered
                self._answered = True
                if (
                    self._speech_worded
                    or not first
                    or self._agent_stopped is None
                    or session.agent_state == "speaking"
                    or not self._interim_words
                    or not self._is_person()
                ):
                    return
                ended = clock()
                # short_speech drops short words said over the agent on
                # purpose: only what was said after the agent stopped counts.
                length = ended - max(started, self._agent_stopped) - VAD_SILENCE_SECONDS
                if LOST_SPEECH_MIN_SECONDS <= length < MUSIC_SECONDS:
                    self._lost_speech_ended = ended

        @session.on("user_input_transcribed")
        def on_transcript(event) -> None:
            if event.transcript.strip():
                self._last_progress = self._words_at = clock()
                self._speech_worded = True
                self._lost_speech_ended = None
                # Interim text protects an ongoing utterance, but may never
                # become a usable turn. Only final speech starts the checks
                # again.
                if event.is_final:
                    self._checks = 0
                    self._spared = False
                    self._lost_asked = False

        @session.on("conversation_item_added")
        def on_item(event) -> None:
            # A text they send during the call (text_watch.py) has no
            # transcript: it shows they are there, as spoken words do.
            if getattr(event.item, "role", None) == "user":
                self._last_progress = self._words_at = clock()
                self._checks = 0
                self._spared = False
                self._lost_asked = False

        @session.on("agent_state_changed")
        def on_agent_state(event) -> None:
            if event.new_state in ("speaking", "thinking"):
                self._last_progress = clock()
                self._heard = False
                self._agent_stopped = None
                self._lost_speech_ended = None
                if (
                    event.new_state == "speaking"
                    and self._goodbye is not None
                    and getattr(session, "current_speech", None) is self._goodbye
                ):
                    # It plays: from here their words are heard and stop it.
                    self._goodbye.allow_interruptions = True
            elif getattr(event, "old_state", None) == "speaking":
                # Only a turn the caller heard asks them anything.
                self._agent_stopped = self._last_progress = clock()
                self._answered = False

        @session.on("close")
        def on_close(_event) -> None:
            was_finished = self._finished
            self._finished = True
            if self._task and not was_finished:
                self._task.cancel()

    def start(self) -> None:
        if self._task is None and not self._finished:
            self._last_progress = self._clock()
            # Speech before the greeting ended (over it, or over hold music)
            # is not an answer to anything.
            self._speech_started = None
            self._lost_speech_ended = None
            self._task = asyncio.create_task(self._run(), name="conversation_recovery")

    @property
    def saying_goodbye(self) -> bool:
        """The goodbye is being said: any word of theirs keeps the call, also
        one too short to stop the agent elsewhere (short_speech.py)."""
        return self._goodbye is not None

    def _track_audio(self, on: bool) -> None:
        now = self._clock()
        if on and not self._audio_on and now - self._audio_ended > GAP_SECONDS:
            self._audio_started = now
        elif not on and self._audio_on:
            self._audio_ended = now
        self._audio_on = on

    def _may_be_music(self) -> bool:
        """Audio plays, or just stopped, and is not judged as music yet."""
        now = self._clock()
        return (
            self._audio_on or now - self._audio_ended <= GAP_SECONDS
        ) and now - self._audio_started < MUSIC_CHECK_SECONDS

    async def check(self) -> None:
        if self._finished:
            return
        if not self._can_recover() or self._session.agent_state in (
            "speaking",
            "thinking",
        ):
            self._last_progress = self._clock()
            self._heard = False
            self._lost_speech_ended = None
            return
        if (
            self._lost_speech_ended is not None
            and not self._lost_asked
            and self._is_person()
            and self._clock() - self._lost_speech_ended >= LOST_SPEECH_SECONDS
        ):
            # Not one of the checks: it does not bring the hang-up closer.
            # Once per lost answer, until words come through again.
            self._lost_asked = True
            self._lost_speech_ended = None
            self._last_progress = self._clock()
            self._heard = False
            logger.warning(
                "call_id=%s speech got no words; asking caller to repeat",
                self._call_id,
            )
            # The turn is not cleared and the caller can interrupt: a repeat or
            # a late transcript still gets an answer.
            self._session.generate_reply(instructions=CANT_HEAR, tool_choice="none")
            return
        if self._is_ringing() or not self._is_person():
            self._last_progress = self._clock()
            self._heard = False
            return
        heard = self._heard or self._audio_on
        wait = (
            NO_INTERIM_CHECK_SECONDS
            if heard and not self._interim_words
            else CHECK_SECONDS
        )
        idle = self._clock() - self._last_progress
        # Audio that may be music puts a check off by MUSIC_CHECK_SECONDS at
        # most: short bursts a little more than GAP_SECONDS apart each start
        # a new stretch, and would otherwise put it off for good.
        if idle < wait or (self._may_be_music() and idle < wait + MUSIC_CHECK_SECONDS):
            return
        self._last_progress = self._clock()
        self._heard = False
        if self._checks >= MAX_CHECKS:
            await self._give_up()
            return
        self._checks += 1
        logger.warning(
            "call_id=%s conversation stalled (check %d of %d); %s",
            self._call_id,
            self._checks,
            MAX_CHECKS,
            "asking caller to repeat" if heard else "asking if anyone is there",
        )
        self._prompt(CANT_HEAR if heard else STILL_THERE)

    def _prompt(self, instructions: str) -> SpeechHandle:
        self._session.clear_user_turn()
        # No tools during a recovery prompt. Uninterruptible: LiveKit holds an
        # interruptible line back until the other party is silent, which under
        # constant noise is never. The prompt uses the call language.
        return self._session.generate_reply(
            instructions=instructions,
            tool_choice="none",
            allow_interruptions=False,
        )

    async def _give_up(self) -> None:
        """Every check went unanswered: say goodbye, then end the call,
        unless the other party is heard or the agent may not end it any more
        (a handover contact picked up, a hold began)."""
        logger.warning(
            "call_id=%s no answer to %d checks; saying goodbye",
            self._call_id,
            MAX_CHECKS,
        )
        started = self._clock()
        try:
            self._goodbye = self._prompt(NO_ANSWER_GOODBYE)
            await finish_goodbye(self._goodbye, self._call_id)
        except Exception:
            logger.exception("call_id=%s goodbye failed", self._call_id)
        finally:
            self._goodbye = None
        if self._words_at >= started or not self._can_recover():
            logger.info("call_id=%s call kept open after the goodbye", self._call_id)
            self._last_progress = self._clock()
            return
        if self._audio_started >= started and not self._spared:
            # Someone spoke up after a silence. LiveKit sends speech-to-text
            # no audio until the goodbye plays, so their words may be lost:
            # ask them to repeat as soon as they stop. Noise that was there
            # before does not count.
            logger.info("call_id=%s heard during the goodbye; asking", self._call_id)
            self._spared = True
            self._checks = MAX_CHECKS - 1
            self._heard = True
            # The longer of the two waits, so it is over for any speech-to-text.
            self._last_progress = self._clock() - NO_INTERIM_CHECK_SECONDS
            return
        self._finished = True
        logger.warning("call_id=%s ending stalled call", self._call_id)
        await self._on_exhausted()

    async def _run(self) -> None:
        while not self._finished:
            await asyncio.sleep(1.0)
            try:
                await self.check()
            except Exception:
                logger.exception("conversation recovery failed")

    async def aclose(self) -> None:
        self._finished = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
