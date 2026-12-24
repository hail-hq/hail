"""Short sounds said over the agent do not stop it; insisting does.

Speech that starts while the agent is speaking reaches the session only once
it adds up to ``INSIST_SECONDS`` within a few seconds. An "okay", a cough or
one word from a television is shorter and is dropped, so the agent keeps
talking and does not answer it. Someone who keeps talking, or repeats a word,
takes over after about a second, and their first words are kept. The rule
uses the length of speech, never its words, so it works the same in every
language. Speech that starts while the agent is silent is never dropped.

While the agent is writing a reply (it is "thinking"), short speech waits:
it reaches the session once the reply has played, so a "Hello?" from a
caller who waits does not throw the reply away and start it again. Their
words are kept and answered next. Speech that insists still stops the
reply, once: after a reply was thrown away before any of it played, all
speech waits until the next one has played. So a caller who keeps asking
"Are you there?" hears an answer after at most two replies' time, never a
silence that starts over with each word.

Known limits:
- A one-word answer said while the agent is still talking is dropped. Said
  once the agent stops, it is heard.
- While a slow model is still writing a reply, the agent counts as speaking
  although its first part has already played.
- A short correction said while the agent writes its reply ("No, Tuesday")
  is answered after that reply, not in it.
"""

from __future__ import annotations

import asyncio
import contextlib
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
Verdict = Literal["pass", "drop", "insist", "wait"]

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
        # The agent is writing a reply, and whether their words already
        # stopped a reply that was being written, with none played since:
        # from then on other speech waits, so a reply is stopped only once.
        self._writing = False
        self._stopped_once = False
        # The agent plays a reply, and whether the latest stretch of their
        # speech overlapped the writing of a reply: its text, also text that
        # arrives once that reply plays, waits for it like text said while
        # it was written.
        self._speaking = False
        self._began_writing = False
        # Told when the agent stops writing or speaking: speech that waited
        # may reach the session now.
        self._on_free: list[Callable[[], None]] = []
        # Final transcripts the filters hold back for a reply (``wait``),
        # and whether they are let through now, whatever the agent does.
        self.words_waiting = 0
        self._release = False

    def on_state(
        self, state: str | None, now: float, agent_speaking: bool = False
    ) -> None:
        if state == "speaking":
            if self._started is None:
                if self._insisted:
                    # Lengths that already stopped the agent are not counted
                    # again against its next reply.
                    self._done.clear()
                    self._insisted = False
                self._started = now
                self._over_agent = agent_speaking
                self._began_writing = self._writing
        elif self._started is not None:
            length = max(0.0, now - self._started - VAD_SILENCE_SECONDS)
            self._done.append((self._started, now, length, self._over_agent))
            self._started = None

    def on_agent_stopped(self, now: float) -> None:
        self._agent_stopped = now

    def on_agent_state(self, old: str | None, new: str | None, now: float) -> None:
        """The session's ``agent_state_changed``: "thinking" while it writes
        a reply, "speaking" while it plays."""
        if old == "speaking":
            self.on_agent_stopped(now)
        self._speaking = new == "speaking"
        if new == "thinking":
            if self._started is not None:
                # Speech still going on when the reply starts to be written.
                self._began_writing = True
            self._writing = True
            return
        if new == "speaking":
            # A reply plays: speech may stop the next one again.
            self._stopped_once = False
        self._writing = False
        if new != "speaking":
            self.notify_free()

    def set_words_waiting(self, count: int) -> None:
        self.words_waiting = count
        if not count:
            self._release = False

    def release_waiting(self) -> None:
        """Let the words that wait reach the session now: the call stays
        open for them, and the reply written next is the one that answers
        them."""
        if self.words_waiting:
            self._release = True
            self.notify_free()

    def notify_free(self) -> None:
        """Tell the filters that words which waited may pass now, if the
        verdict lets them: the agent is free, or a held tool runs."""
        for notify in list(self._on_free):
            notify()

    def when_free(self, notify: Callable[[], None]) -> Callable[[], None]:
        """Call ``notify`` each time the agent stops writing or speaking.
        Returns the function that stops it."""
        self._on_free.append(notify)

        def stop() -> None:
            with contextlib.suppress(ValueError):
                self._on_free.remove(notify)

        return stop

    def verdict(self, now: float, replies_wait: bool = True) -> Verdict:
        """``replies_wait`` False: no reply is being written although the
        agent says "thinking" (a held tool runs), so speech never waits and
        never counts as a stop of a reply."""
        if self._release:
            return "pass"
        recent = [d for d in self._done if now - d[1] <= RECENT_SECONDS]
        if replies_wait and (self._writing or (self._speaking and self._began_writing)):
            # Text of speech said while the reply was written can arrive
            # after it starts to play: it waits for it all the same.
            writing = self._while_writing(now, recent)
            if writing is not None:
                return writing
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
        return "drop"

    def _while_writing(
        self, now: float, recent: list[tuple[float, float, float, bool]]
    ) -> Verdict | None:
        """Speech said while a reply is being written waits for it, unless
        it insists and their words did not already stop a reply that never
        played. Text of a stretch that ended before the writing began is
        part of the turn being answered: ``None``, the usual verdict."""
        if self._insisted:
            # The stretch that stopped the reply: all of its text passes.
            return "insist"
        if self._started is None and not recent:
            # Text with no speech heard: nothing to measure, let it through.
            # It does not count as a stop: a verdict asked with no text
            # (words that waited, on a free notice) must not change state.
            return "pass"
        if not self._began_writing:
            return None
        if self._stopped_once:
            return "wait"
        if self._started is not None:
            length = max(0.0, now - self._started - VAD_SILENCE_SECONDS)
        else:
            length = recent[-1][2]
        if length >= INSIST_SECONDS:
            self._insisted = True
            # Only a reply thrown away before any of it played counts: one
            # that plays is stopped like any reply, and the next one may be
            # stopped again.
            if self._writing:
                self._stopped_once = True
            return "insist"
        return "wait"


async def drop_short_speech(
    events: AsyncIterable[Any],
    verdict: Callable[[], Verdict],
    clock: Callable[[], float] = time.monotonic,
    when_free: Callable[[Callable[[], None]], Callable[[], None]] | None = None,
    on_waiting: Callable[[int], None] | None = None,
) -> AsyncIterator[Any]:
    """Pass speech events through, without text that gets a "drop" verdict.

    Dropped final transcripts are kept for a moment: when the other party
    turns out to be insisting, their first words are passed on first.

    Final transcripts that get a "wait" verdict are passed on, in order,
    once ``when_free`` reports the agent free and the verdict no longer
    says "wait", or before the next text that passes. ``on_waiting`` is
    told how many wait each time that changes.
    """
    held: deque[tuple[float, Any]] = deque(maxlen=4)
    waiting: list[Any] = []

    def report() -> None:
        if on_waiting is not None:
            on_waiting(len(waiting))

    queue: asyncio.Queue[Any] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for event in events:
                queue.put_nowait(event)
        finally:
            queue.put_nowait(_END)

    reader = asyncio.ensure_future(pump())
    stop = when_free(lambda: queue.put_nowait(_FREE)) if when_free else None
    try:
        while True:
            event = await queue.get()
            if event is _END:
                reader.result()  # the source's own error, if any
                return
            if event is _FREE:
                if waiting and verdict() != "wait":
                    logger.debug("words said while the agent wrote are passed on")
                    kept_words = list(waiting)
                    waiting.clear()
                    report()
                    for kept in kept_words:
                        yield kept
                continue
            if getattr(event, "type", None) not in _TEXT_EVENTS:
                yield event
                continue
            decision = verdict()
            if decision == "wait":
                if event.type == SpeechEventType.FINAL_TRANSCRIPT:
                    waiting.append(event)
                    report()
                continue
            if decision == "drop":
                if event.type == SpeechEventType.FINAL_TRANSCRIPT:
                    held.append((clock(), event))
                    logger.debug("short speech over the agent was dropped")
                continue
            kept_words = list(waiting)
            if waiting:
                waiting.clear()
                report()
            for kept in kept_words:
                yield kept
            if decision == "insist":
                now = clock()
                for at, kept in held:
                    if now - at <= RECENT_SECONDS:
                        yield kept
            held.clear()
            yield event
    finally:
        if waiting:
            waiting.clear()
            report()
        if stop is not None:
            stop()
        if not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader


_END = object()
_FREE = object()
