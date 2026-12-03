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
repeated words would otherwise never add up. At a stretch end the dropped
words are passed on at once, and the session stops the agent for them as for
any other words.

Known limits:
- A one-word answer said while the agent is still talking is dropped. Said
  once the agent stops, it is heard.
- While a slow model is still writing a reply, the agent counts as speaking
  although its first part has already played.
"""

from __future__ import annotations

import asyncio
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
        # (started, ended, length, started over the agent)
        self._done: deque[tuple[float, float, float, bool]] = deque(maxlen=8)
        # Starts of the stretches that had text dropped: sound alone never
        # adds up to insisting at a stretch end.
        self._dropped: set[float] = set()

    def on_state(
        self, state: str | None, now: float, agent_speaking: bool = False
    ) -> bool:
        """Returns True when the stretch that just ended makes the dropped
        speech over the agent long enough to be insisting: the dropped words
        are passed on now (see ``drop_short_speech``)."""
        if state == "speaking":
            if self._started is None:
                if self._insisted:
                    # Lengths that already stopped the agent are not counted
                    # again against its next reply.
                    self._done.clear()
                    self._dropped.clear()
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
        if self._insisted:
            return False
        self._dropped &= {started for started, _, _, _ in self._done}
        total = sum(
            length
            for started, ended, length, over in self._done
            if over and started in self._dropped and now - ended <= RECENT_SECONDS
        )
        if total < INSIST_SECONDS:
            return False
        self._insisted = True
        return True

    def on_agent_stopped(self, now: float) -> None:
        self._agent_stopped = now

    def verdict(self, now: float) -> Verdict:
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
        self._dropped.add(started)
        return "drop"


_END = object()
_INSISTING = object()


async def _pump(events: AsyncIterable[Any], queue: asyncio.Queue[Any]) -> None:
    try:
        async for event in events:
            queue.put_nowait(event)
    except Exception as exc:
        queue.put_nowait(exc)
    else:
        queue.put_nowait(_END)


async def _watch(insisting: asyncio.Event, queue: asyncio.Queue[Any]) -> None:
    while True:
        await insisting.wait()
        insisting.clear()
        queue.put_nowait(_INSISTING)


async def drop_short_speech(
    events: AsyncIterable[Any],
    verdict: Callable[[], Verdict],
    clock: Callable[[], float] = time.monotonic,
    insisting: asyncio.Event | None = None,
) -> AsyncIterator[Any]:
    """Pass speech events through, without text that gets a "drop" verdict.

    Dropped final transcripts are kept for a moment: when the other party
    turns out to be insisting, their first words are passed on first. That
    happens with the next text that insists, or at once when ``insisting``
    is set (a stretch of speech ended and its length made it insisting).
    """
    held: deque[tuple[float, Any]] = deque(maxlen=4)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    tasks = [asyncio.create_task(_pump(events, queue))]
    if insisting is not None:
        tasks.append(asyncio.create_task(_watch(insisting, queue)))
    try:
        while True:
            event = await queue.get()
            if event is _END:
                return
            if isinstance(event, Exception):
                raise event
            if event is _INSISTING:
                now = clock()
                for at, kept in held:
                    if now - at <= RECENT_SECONDS:
                        yield kept
                held.clear()
                continue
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
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
