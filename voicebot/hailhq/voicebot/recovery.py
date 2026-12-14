"""Bounded recovery when noise or a lost transcript stalls a live conversation.

VAD activity is deliberately not progress: otherwise continuous noise would
keep resetting the timer. Interim STT protects legitimate long utterances.
VAD does decide the words of the prompt: after a silent line the agent asks
whether they are still there, never to repeat something nobody said.
https://docs.livekit.io/reference/agents/events/
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from hailhq.voicebot.hold import MUSIC_SECONDS
from hailhq.voicebot.short_speech import VAD_SILENCE_SECONDS
from livekit.agents import AgentSession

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


class ConversationRecovery:
    def __init__(
        self,
        session: AgentSession,
        *,
        on_exhausted: Callable[[], Awaitable[None]],
        can_recover: Callable[[], bool],
        is_person: Callable[[], bool] = lambda: True,
        timeout: float = 20.0,
        call_id: UUID | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self._on_exhausted = on_exhausted
        self._can_recover = can_recover
        # A phone menu is not a person: its tones are never a lost answer.
        self._is_person = is_person
        # Without interim words, a long answer has no words until its final
        # transcript, which can come after the lost-answer wait: only the
        # full stall timeout applies then.
        stt = getattr(session, "stt", None)
        self._interim_words = bool(
            getattr(getattr(stt, "capabilities", None), "interim_results", True)
        )
        self._timeout = timeout
        self._clock = clock
        self._call_id = call_id
        self._last_progress = clock()
        self._attempted = False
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
                self._last_progress = clock()
                self._speech_worded = True
                self._lost_speech_ended = None
                # Interim text protects an ongoing utterance, but may never
                # become a usable turn. Only final speech earns another prompt.
                if event.is_final:
                    self._attempted = False
                    self._lost_asked = False

        @session.on("agent_state_changed")
        def on_agent_state(event) -> None:
            if event.new_state in ("speaking", "thinking"):
                self._last_progress = clock()
                self._heard = False
                self._agent_stopped = None
                self._lost_speech_ended = None
            elif getattr(event, "old_state", None) == "speaking":
                # Only a turn the caller heard asks them anything.
                self._agent_stopped = clock()
                self._answered = False

        @session.on("close")
        def on_close(_event) -> None:
            was_finished = self._finished
            self._finished = True
            if self._task and not was_finished:
                self._task.cancel()

    def start(self) -> None:
        if self._task is None and self._timeout > 0 and not self._finished:
            self._last_progress = self._clock()
            # Speech before the greeting ended (over it, or over hold music)
            # is not an answer to anything.
            self._speech_started = None
            self._lost_speech_ended = None
            self._task = asyncio.create_task(self._run(), name="conversation_recovery")

    async def check(self) -> None:
        if self._finished or self._timeout <= 0:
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
            # Not a recovery attempt: a call never ends sooner than before.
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
        if self._clock() - self._last_progress < self._timeout:
            return
        self._last_progress = self._clock()
        heard, self._heard = self._heard, False
        if self._attempted:
            self._finished = True
            logger.warning(
                "call_id=%s recovery exhausted; ending stalled call", self._call_id
            )
            await self._on_exhausted()
            return
        self._attempted = True
        logger.warning(
            "call_id=%s conversation stalled; %s",
            self._call_id,
            "asking caller to repeat" if heard else "asking if anyone is there",
        )
        self._session.clear_user_turn()
        # No tools during a recovery prompt. Uninterruptible playout breaks a
        # repeated noise/false-interruption loop; the prompt uses the call language.
        self._session.generate_reply(
            instructions=CANT_HEAR if heard else STILL_THERE,
            tool_choice="none",
            allow_interruptions=False,
        )

    async def _run(self) -> None:
        while not self._finished:
            await asyncio.sleep(min(1.0, self._timeout))
            try:
                await self.check()
            except Exception:
                logger.exception("conversation recovery failed")

    async def aclose(self) -> None:
        self._finished = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
