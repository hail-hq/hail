"""Short sounds said over the agent do not stop it; insisting does.

Speech that starts while the agent is speaking reaches the session only once
it adds up to ``INSIST_SECONDS`` within a few seconds. An "okay", a cough or
one word from a television is shorter and is dropped, so the agent keeps
talking and does not answer it. Someone who keeps talking takes over after
about a second, and so does someone who says a second short phrase within a
few seconds of the first. Their first words are kept. The rule uses the length
of speech and the number of phrases, never the words, so it works the same in
every language. Speech that starts while the agent is silent is never dropped.

Known limits:
- A one-word answer said while the agent is still talking is dropped. Said
  once the agent stops, it is heard.
- While a slow model is still writing a reply, the agent counts as speaking
  although its first part has already played.
- Two short sounds with words within a few seconds stop the agent, also two
  acknowledgements ("mhm", then "yes") or two words from a television.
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
# How long a dropped phrase is kept to be passed on: its stretch may have
# started RECENT_SECONDS before the next one, whose text arrives later still.
HELD_SECONDS = RECENT_SECONDS + 2.0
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
        # The start of the stretch whose short phrase was dropped last.
        self._short_phrase: float | None = None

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
                    self._short_phrase = None
                self._started = now
                self._over_agent = agent_speaking
        elif self._started is not None:
            length = max(0.0, now - self._started - VAD_SILENCE_SECONDS)
            self._done.append((self._started, now, length, self._over_agent))
            self._started = None

    def on_agent_stopped(self, now: float) -> None:
        self._agent_stopped = now
        # A short phrase over this reply does not count against the next one.
        self._short_phrase = None

    def verdict(self, now: float, phrase: bool = False) -> Verdict:
        """``phrase``: the text being judged is a finished phrase (a final
        transcript with words), not text that is still changing."""
        recent = [d for d in self._done if now - d[1] <= RECENT_SECONDS]
        if self._started is not None:
            if not self._over_agent:
                self._short_phrase = None
                return "pass"
            started = self._started
            # The same measure as a finished stretch: the text can arrive
            # while the VAD still waits for silence.
            total = max(0.0, now - started - VAD_SILENCE_SECONDS)
            spoke_until = now
        elif not recent or not recent[-1][3]:
            self._short_phrase = None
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
        if phrase:
            # A phrase's text often arrives before the VAD reports its end,
            # so short phrases measure shorter than they were and may never
            # add up. A phrase in a second stretch soon after is insisting,
            # whatever its length. Stretches are told apart and timed by
            # their start, so several transcripts of one stretch count once
            # and a late transcript does not move the window.
            earlier = self._short_phrase
            if earlier is None or started - earlier > RECENT_SECONDS:
                self._short_phrase = started
            elif started != earlier:
                self._insisted = True
                self._short_phrase = None
                return "insist"
        return "drop"


def _has_words(event: Any) -> bool:
    alternatives = getattr(event, "alternatives", None) or []
    return any((getattr(a, "text", "") or "").strip() for a in alternatives)


async def drop_short_speech(
    events: AsyncIterable[Any],
    verdict: Callable[[bool], Verdict],
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[Any]:
    """Pass speech events through, without text that gets a "drop" verdict.

    ``verdict`` is told whether the text is a finished phrase (a final
    transcript with words). Dropped final transcripts are kept for a moment:
    when the other party turns out to be insisting, their first words are
    passed on first.
    """
    held: deque[tuple[float, Any]] = deque(maxlen=4)
    async for event in events:
        if getattr(event, "type", None) not in _TEXT_EVENTS:
            yield event
            continue
        final = event.type == SpeechEventType.FINAL_TRANSCRIPT
        decision = verdict(final and _has_words(event))
        if decision == "drop":
            if final:
                held.append((clock(), event))
                logger.debug("short speech over the agent was dropped")
            continue
        if decision == "insist":
            now = clock()
            for at, kept in held:
                if now - at <= HELD_SECONDS:
                    yield kept
        held.clear()
        yield event
