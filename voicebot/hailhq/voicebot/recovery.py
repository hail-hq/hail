"""Bounded recovery when noise or a lost transcript stalls a live conversation.

VAD activity is deliberately not progress: otherwise continuous noise would
keep resetting the timer. Interim STT protects legitimate long utterances.
https://docs.livekit.io/reference/agents/events/

Sound without words is told to the other party early. When they make sound
twice in a row and no word comes out of it (noise, music, a line too bad to
transcribe), the agent says that it cannot hear them clearly, long before the
stall timer. That notice never brings the hang-up forward.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from hailhq.core.prompts import UNCLEAR_LINE_INSTRUCTIONS
from hailhq.voicebot.short_speech import VAD_SILENCE_SECONDS
from livekit.agents import AgentSession

logger = logging.getLogger("hailhq.voicebot")

# A stretch of sound this long with no word in it counts. Shorter is a cough.
WORDLESS_SECONDS = 1.5
# How long a stretch may wait for its transcript before it counts as wordless.
WORDLESS_GRACE_SECONDS = 1.5
# This many wordless stretches in a row, this close together, are told.
WORDLESS_COUNT = 2
WORDLESS_WINDOW_SECONDS = 30.0
# Sound that never stops is told once it has lasted this long without a word.
WORDLESS_ONGOING_SECONDS = 6.0
# At most this many notices on one call: a noisy line is not nagged.
MAX_UNCLEAR_NOTICES = 2


class ConversationRecovery:
    def __init__(
        self,
        session: AgentSession,
        *,
        on_exhausted: Callable[[], Awaitable[None]],
        can_recover: Callable[[], bool],
        timeout: float = 20.0,
        call_id: UUID | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self._on_exhausted = on_exhausted
        self._can_recover = can_recover
        self._timeout = timeout
        self._clock = clock
        self._call_id = call_id
        self._last_progress = clock()
        self._attempted = False
        self._finished = False
        self._task: asyncio.Task | None = None
        # Sound without words (see the module docstring).
        self._sound_started: float | None = None  # a stretch in progress
        self._sound_ended: tuple[float, float] | None = None  # (ended, length)
        self._wordless: list[float] = []  # when each wordless stretch ended
        self._notices = 0
        # True while the notice is spoken: it is not progress, so the stall
        # timer and the hang-up after it run as if it was never said.
        self._telling = False

        @session.on("user_state_changed")
        def on_user_state(event) -> None:
            now = clock()
            if event.new_state == "speaking":
                # Sound over the agent's own speech is judged elsewhere
                # (short_speech.py drops its text): it is not counted here.
                over_agent = session.agent_state == "speaking"
                self._sound_started = None if over_agent else now
                self._sound_ended = None
            elif self._sound_started is not None:
                length = now - self._sound_started - VAD_SILENCE_SECONDS
                self._sound_ended = (now, length)
                self._sound_started = None

        @session.on("user_input_transcribed")
        def on_transcript(event) -> None:
            if event.transcript.strip():
                # Words came out: nothing about this sound is unclear.
                self._telling = False
                self._sound_ended = None
                self._wordless.clear()
                if self._sound_started is not None:
                    self._sound_started = clock()
                self._last_progress = clock()
                # Interim text protects an ongoing utterance, but may never
                # become a usable turn. Only final speech earns another prompt.
                if event.is_final:
                    self._attempted = False

        @session.on("agent_state_changed")
        def on_agent_state(event) -> None:
            if event.new_state in ("speaking", "thinking"):
                if not self._telling:
                    self._last_progress = clock()
            else:
                self._telling = False

        @session.on("close")
        def on_close(_event) -> None:
            was_finished = self._finished
            self._finished = True
            if self._task and not was_finished:
                self._task.cancel()

    def start(self) -> None:
        if self._task is None and self._timeout > 0 and not self._finished:
            self._last_progress = self._clock()
            # Sound from before the opening (the pickup) is not judged.
            self._sound_started = self._sound_ended = None
            self._wordless.clear()
            self._task = asyncio.create_task(self._run(), name="conversation_recovery")

    def _sound_without_words(self) -> bool:
        """Whether the other party made sound twice in a row, or for a long
        time, and no word came out of it."""
        now = self._clock()
        if self._sound_ended is not None:
            ended, length = self._sound_ended
            # A transcript can arrive after its sound: wait for it.
            if now - ended >= WORDLESS_GRACE_SECONDS:
                self._sound_ended = None
                if length >= WORDLESS_SECONDS:
                    self._wordless.append(ended)
        self._wordless = [
            at for at in self._wordless if now - at <= WORDLESS_WINDOW_SECONDS
        ]
        ongoing = (
            self._sound_started is not None
            and now - self._sound_started >= WORDLESS_ONGOING_SECONDS
        )
        return ongoing or len(self._wordless) >= WORDLESS_COUNT

    def _tell_unclear_line(self) -> None:
        self._notices += 1
        self._telling = True
        self._wordless.clear()
        self._sound_ended = None
        if self._sound_started is not None:
            self._sound_started = self._clock()
        logger.info("call_id=%s sound without words; telling the caller", self._call_id)
        # The stuck turn has no words: drop it, or the notice waits for it.
        self._session.clear_user_turn()
        self._session.generate_reply(
            instructions=UNCLEAR_LINE_INSTRUCTIONS, tool_choice="none"
        )

    async def check(self) -> None:
        if self._finished or self._timeout <= 0:
            return
        unclear = self._sound_without_words()
        if not self._can_recover() or self._session.agent_state in (
            "speaking",
            "thinking",
        ):
            if not self._telling:
                self._last_progress = self._clock()
            return
        if self._clock() - self._last_progress < self._timeout:
            # Not stalled yet. Once the stall prompt was said, it already
            # told them, so no notice follows it.
            if unclear and not self._attempted and self._notices < MAX_UNCLEAR_NOTICES:
                self._tell_unclear_line()
            return
        self._last_progress = self._clock()
        if self._attempted:
            self._finished = True
            logger.warning(
                "call_id=%s recovery exhausted; ending stalled call", self._call_id
            )
            await self._on_exhausted()
            return
        self._attempted = True
        logger.warning(
            "call_id=%s conversation stalled; asking caller to repeat", self._call_id
        )
        self._session.clear_user_turn()
        # No tools during a recovery prompt. Uninterruptible playout breaks a
        # repeated noise/false-interruption loop; the prompt uses the call language.
        self._session.generate_reply(
            instructions=(
                "In the conversation's language, briefly tell the caller you are "
                "having trouble hearing them and ask them to repeat. One sentence."
            ),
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
