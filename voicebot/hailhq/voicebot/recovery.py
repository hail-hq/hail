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

from hailhq.core.prompts import STALL_PROMPT_INSTRUCTIONS, UNCLEAR_LINE_INSTRUCTIONS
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
# No notice this close before the stall prompt, and no stall prompt this soon
# after a notice ended: they say the same thing, and the other party needs
# time to answer the first one.
NOTICE_BEFORE_STALL_SECONDS = 8.0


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
        self._sound_started: float | None = None  # a stretch being judged
        self._sound_has_words = False
        # Finished stretches (ended, length) whose transcript may still come.
        self._pending: list[tuple[float, float]] = []
        self._wordless: list[float] = []  # when each wordless stretch ended
        # Text of a turn that has not ended yet: a notice would throw it away.
        self._text_pending = False
        self._last_text = ""
        self._notices = 0
        self._notice_ended: float | None = None
        # True while the notice is spoken: it is not progress, so the stall
        # timer runs as if it was never said.
        self._telling = False

        @session.on("user_state_changed")
        def on_user_state(event) -> None:
            now = clock()
            if event.new_state == "speaking":
                # Sound over the agent's own speech is judged elsewhere
                # (short_speech.py drops its text): it is not counted here.
                # Nor is sound while a reply or the notice is prepared: the
                # session may hear none of it (a line that cannot be talked
                # over gets silence in place of the other party's audio).
                over_agent = self._telling or session.agent_state in (
                    "speaking",
                    "thinking",
                )
                self._sound_started = None if over_agent else now
                self._sound_has_words = False
            elif self._sound_started is not None:
                if not self._sound_has_words:
                    length = now - self._sound_started - VAD_SILENCE_SECONDS
                    self._pending.append((now, length))
                self._sound_started = None

        @session.on("user_input_transcribed")
        def on_transcript(event) -> None:
            if event.transcript.strip():
                # Words came out: nothing about this sound is unclear.
                self._telling = False
                self._pending.clear()
                self._wordless.clear()
                self._sound_has_words = True
                self._text_pending = True
                self._last_text = event.transcript.strip()
                self._last_progress = clock()
                # Interim text protects an ongoing utterance, but may never
                # become a usable turn. Only final speech earns another prompt.
                if event.is_final:
                    self._attempted = False

        @session.on("conversation_item_added")
        def on_item(event) -> None:
            item = getattr(event, "item", None)
            if getattr(item, "role", None) != "user":
                return
            # A user item can also be a text they sent during the call: only
            # the item with the spoken words ends the spoken turn.
            text = getattr(item, "text_content", None)
            if text is None or self._last_text in text:
                self._text_pending = False  # their turn ended with its text

        @session.on("agent_state_changed")
        def on_agent_state(event) -> None:
            if event.new_state in ("speaking", "thinking"):
                if not self._telling:
                    self._last_progress = clock()
            else:
                if self._telling:
                    self._notice_ended = clock()
                self._telling = False
                # Sound that goes on is judged from the moment the agent is
                # quiet, also when it began while the agent spoke.
                self._restart_ongoing_sound()

        @session.on("close")
        def on_close(_event) -> None:
            was_finished = self._finished
            self._finished = True
            if self._task and not was_finished:
                self._task.cancel()

    def _restart_ongoing_sound(self) -> None:
        speaking = getattr(self._session, "user_state", None) == "speaking"
        self._sound_started = self._clock() if speaking else None
        self._sound_has_words = False

    def start(self) -> None:
        if self._task is None and self._timeout > 0 and not self._finished:
            self._last_progress = self._clock()
            # Sound from before the opening (the pickup) is not judged, and
            # the pickup's words were answered by the opening.
            self._text_pending = False
            self._pending.clear()
            self._wordless.clear()
            self._restart_ongoing_sound()
            self._task = asyncio.create_task(self._run(), name="conversation_recovery")

    def _sound_without_words(self) -> bool:
        """Whether the other party made sound twice in a row, or for a long
        time, and no word came out of it."""
        now = self._clock()
        waiting = []
        for ended, length in self._pending:
            # A transcript can arrive after its sound: wait for it.
            if now - ended < WORDLESS_GRACE_SECONDS:
                waiting.append((ended, length))
            elif length >= WORDLESS_SECONDS:
                self._wordless.append(ended)
        self._pending = waiting
        self._wordless = [
            at for at in self._wordless if now - at <= WORDLESS_WINDOW_SECONDS
        ]
        ongoing = (
            self._sound_started is not None
            and not self._sound_has_words
            and now - self._sound_started >= WORDLESS_ONGOING_SECONDS
        )
        return ongoing or len(self._wordless) >= WORDLESS_COUNT

    def _tell_unclear_line(self) -> None:
        try:
            # The stuck turn has no words: drop it. The notice cannot be
            # talked over: sound that never stops would hold it back forever.
            self._session.clear_user_turn()
            self._session.generate_reply(
                instructions=UNCLEAR_LINE_INSTRUCTIONS,
                tool_choice="none",
                allow_interruptions=False,
            )
        except Exception:
            # Often the call just ended. A failed notice is not counted, and
            # the same sound does not ask for it again every second.
            logger.warning(
                "call_id=%s could not tell the caller the line is unclear",
                self._call_id,
                exc_info=True,
            )
            self._forget_sound()
            return
        logger.info("call_id=%s sound without words; telling the caller", self._call_id)
        self._notices += 1
        self._telling = True
        self._forget_sound()

    def _forget_sound(self) -> None:
        self._pending.clear()
        self._wordless.clear()
        self._restart_ongoing_sound()

    async def check(self) -> None:
        if self._finished or self._timeout <= 0:
            return
        if not self._can_recover():
            # A phone menu, or a call handed over: sound from that time is
            # never told once the conversation is back.
            self._pending.clear()
            self._wordless.clear()
            self._sound_started = None
            if not self._telling:
                self._last_progress = self._clock()
            return
        unclear = self._sound_without_words()
        if self._session.agent_state in ("speaking", "thinking"):
            if not self._telling:
                self._last_progress = self._clock()
            return
        elapsed = self._clock() - self._last_progress
        if elapsed < self._timeout:
            if (
                unclear
                and not self._attempted
                and not self._text_pending
                and self._notices < MAX_UNCLEAR_NOTICES
                and self._timeout - elapsed >= NOTICE_BEFORE_STALL_SECONDS
            ):
                self._tell_unclear_line()
            return
        if (
            not self._attempted
            and self._notice_ended is not None
            and self._clock() - self._notice_ended < NOTICE_BEFORE_STALL_SECONDS
        ):
            return  # they are still answering the notice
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
        self._text_pending = False
        # No tools during a recovery prompt. Uninterruptible playout breaks a
        # repeated noise/false-interruption loop; the prompt uses the call language.
        self._session.generate_reply(
            instructions=STALL_PROMPT_INSTRUCTIONS,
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
