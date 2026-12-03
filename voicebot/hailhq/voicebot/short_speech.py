"""Short sounds said over the agent do not stop it; insisting does.

Speech that starts while the agent is speaking reaches the session only once
it adds up to ``INSIST_SECONDS`` within a few seconds. An "okay", a cough or
one word from a television is shorter and is dropped, so the agent keeps
talking and does not answer it. Someone who keeps talking, or repeats a word,
takes over after about a second, and their first words are kept. The rule
uses the length of speech, never its words, so it works the same in every
language. Speech that starts while the agent is silent is never dropped.

The length is judged twice: when text arrives, and when a stretch of speech
ends. Text often arrives before the end of its stretch is known, so short
repeated words would otherwise never add up.

Known limits:
- A one-word answer said while the agent is still talking is dropped. Said
  once the agent stops, it is heard.
- While a slow model is still writing a reply, the agent counts as speaking
  although its first part has already played.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import Any, Literal

from livekit.agents.stt import SpeechEventType

INSIST_SECONDS = 0.8
# Speech this recent still counts: a transcript arrives after its speech
# ended, and repeated short words add up.
RECENT_SECONDS = 3.0
# The session reports the end of speech this long after it ended (the VAD's
# silence wait), so a finished stretch is shorter than the time between events.
VAD_SILENCE_SECONDS = 0.55
_TEXT_EVENTS = (
    SpeechEventType.INTERIM_TRANSCRIPT,
    SpeechEventType.PREFLIGHT_TRANSCRIPT,
    SpeechEventType.FINAL_TRANSCRIPT,
)
Verdict = Literal["pass", "drop", "insist"]

logger = logging.getLogger(__name__)


class SpeechLength:
    """How long the other party has spoken over the agent, from the session's
    ``user_state_changed`` events."""

    def __init__(self) -> None:
        self._started: float | None = None
        self._over_agent = False
        # Once a stretch insists, all of its text passes.
        self._insisted = False
        self._agent_stopped: float | None = None
        # When text was last dropped: sound alone never stops the agent.
        self._dropped_text: float | None = None
        # Insisting was found at the end of a stretch: the next text passes
        # with the words dropped before it.
        self._late_insist = False
        # (started, ended, length, started over the agent)
        self._done: deque[tuple[float, float, float, bool]] = deque(maxlen=8)

    def on_state(
        self, state: str | None, now: float, agent_speaking: bool = False
    ) -> bool:
        """Returns True when the stretch that just ended makes the speech
        over the agent long enough to be insisting, and words of it were
        dropped: the caller stops the agent."""
        if state == "speaking":
            if self._started is None:
                if self._insisted:
                    # Lengths that already stopped the agent are not counted
                    # again against its next reply.
                    self._done.clear()
                    self._insisted = False
                self._started = now
                self._over_agent = agent_speaking
        elif self._started is not None:
            length = max(0.0, now - self._started - VAD_SILENCE_SECONDS)
            self._done.append((self._started, now, length, self._over_agent))
            self._started = None
            return self._insists_at_stretch_end(now)
        return False

    def _insists_at_stretch_end(self, now: float) -> bool:
        if self._insisted or not self._done[-1][3]:
            return False
        dropped = self._dropped_text
        if dropped is None or now - dropped > RECENT_SECONDS:
            return False
        total = sum(
            length
            for _, ended, length, over in self._done
            if over and now - ended <= RECENT_SECONDS
        )
        if total < INSIST_SECONDS:
            return False
        self._insisted = True
        self._late_insist = True
        return True

    def on_agent_stopped(self, now: float) -> None:
        self._agent_stopped = now

    def verdict(self, now: float) -> Verdict:
        if self._late_insist:
            self._late_insist = False
            return "insist"
        recent = [d for d in self._done if now - d[1] <= RECENT_SECONDS]
        if self._started is not None:
            if not self._over_agent:
                return "pass"
            started = self._started
            # The same measure as a finished stretch: the text can arrive
            # while the VAD still waits for silence.
            total = max(0.0, now - started - VAD_SILENCE_SECONDS)
            spoke_until = now
        elif not recent or not recent[-1][3]:
            return "pass"  # nothing known, or they spoke into a silence
        else:
            started = recent[-1][0]
            total = 0.0
            spoke_until = recent[-1][1] - VAD_SILENCE_SECONDS
        if self._insisted:
            return "insist"
        total += sum(length for _, _, length, over in recent if over)
        # Speech that runs on after the agent stopped is an answer.
        answered = (
            self._agent_stopped is not None
            and started <= self._agent_stopped < spoke_until
        )
        if answered or total >= INSIST_SECONDS:
            self._insisted = True
            return "insist"
        self._dropped_text = now
        return "drop"


async def drop_short_speech(
    events: AsyncIterable[Any],
    verdict: Callable[[], Verdict],
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[Any]:
    """Pass speech events through, without text that gets a "drop" verdict.

    Dropped final transcripts are kept for a moment: when the other party
    turns out to be insisting, their first words are passed on first.
    """
    held: deque[tuple[float, Any]] = deque(maxlen=4)
    async for event in events:
        if getattr(event, "type", None) not in _TEXT_EVENTS:
            yield event
            continue
        decision = verdict()
        if decision == "drop":
            if event.type == SpeechEventType.FINAL_TRANSCRIPT:
                held.append((clock(), event))
                logger.debug("short speech over the agent was dropped")
            continue
        if decision == "insist":
            now = clock()
            for at, kept in held:
                if now - at <= RECENT_SECONDS:
                    yield kept
        held.clear()
        yield event
