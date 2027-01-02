"""The opening's lines, synthesized ahead of time: on an outbound call while
answering machine detection runs, so the greeting starts the moment a person
is confirmed, and for an opening said in parts, so one part follows another
with no pause.

The greeting text is known before the verdict, but LiveKit starts the text
to speech of a ``say`` only once AMD lets speech play. This module renders
the same audio early, through the same path a ``say`` uses (the agent's
``tts_node`` and the session's text transforms), and hands it to
``session.say(text, audio=...)``, LiveKit's way to play prepared audio:
https://docs.livekit.io/reference/python/livekit/agents/index.html#livekit.agents.AgentSession.say

Fails open: any problem leaves the greeting to the normal text to speech.
A voice that fails here is reported like any voice failure in the call.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable

from livekit import rtc
from livekit.agents import Agent, AgentSession, ModelSettings, utils
from livekit.agents.voice.generation import _TTSGenerationData, perform_tts_inference

logger = logging.getLogger("hailhq.voicebot")


async def _once(text: str) -> AsyncIterator[str]:
    yield text


class _Line:
    """One line of the opening and its audio, as it arrives."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.frames: list[rtc.AudioFrame] = []
        self.done = False
        self.failed = False
        self.changed = asyncio.Event()

    def finish(self) -> None:
        self.done = True
        self.changed.set()


class OpeningAudio:
    """The opening's lines, synthesized ahead of the greeting, in order.

    ``start`` waits for the lines (after the answer, see the caller), then
    synthesizes them; ``prepare`` synthesizes lines known now. An opening
    said in parts (see ``opening_parts`` in the agent) is several lines:
    LiveKit starts a ``say``'s text to speech only when it plays, so a part
    synthesized here follows the one before it with no pause.
    ``audio_for`` returns the frames for one exact line, including frames
    still arriving, or None to synthesize it as usual. A synthesis that
    fails before it is played leaves the line to the normal text to speech;
    one that ends without audio is redone at play time.
    """

    def __init__(self, session: AgentSession, agent: Agent) -> None:
        self._session = session
        self._agent = agent
        self._lines: list[_Line] = []
        self._task: asyncio.Task[None] | None = None
        self._claimed = False
        # Lines whose voice failed while they played: LiveKit does not see
        # it, since it was handed the audio.
        self.cut_short: set[str] = set()

    def start(self, lines: Callable[[], Awaitable[list[str]]]) -> None:
        if getattr(self._session, "tts", None) is None or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(lines), name="opening_audio")

    def prepare(self, lines: list[str]) -> None:
        """Synthesize ``lines`` now, in order: ready for ``audio_for`` at once."""
        if getattr(self._session, "tts", None) is None or self._task is not None:
            return
        self._lines = [_Line(text) for text in lines if text]
        self._task = asyncio.create_task(self._synthesize_all(), name="opening_audio")

    def _synthesize(self, text: str) -> tuple[asyncio.Task[bool], _TTSGenerationData]:
        """LiveKit's synthesis for a ``say``: frames arrive on ``audio_ch``;
        ``error`` is set when the voice failed after its retries."""
        tts = self._session.tts
        return perform_tts_inference(
            node=self._agent.tts_node,
            input=_once(text),
            model_settings=ModelSettings(),
            text_transforms=self._session.options.tts_text_transforms,
            model=tts.model if tts else None,
            provider=tts.provider if tts else None,
        )

    async def _run(self, lines: Callable[[], Awaitable[list[str]]]) -> None:
        try:
            texts = await lines()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("opening line synthesis failed", exc_info=True)
            return
        if not texts or self._claimed:
            return
        self._lines = [_Line(text) for text in texts if text]
        await self._synthesize_all()

    async def _synthesize_all(self) -> None:
        try:
            for line in self._lines:
                await self._synthesize_line(line)
        finally:
            # Cancelled: a line not synthesized yet is said as usual.
            for line in self._lines:
                if not line.done:
                    line.finish()

    async def _synthesize_line(self, line: _Line) -> None:
        try:
            task, data = self._synthesize(line.text)
            try:
                async for frame in data.audio_ch:
                    line.frames.append(frame)
                    line.changed.set()
            finally:
                await utils.aio.cancel_and_wait(task)
            if data.error is not None:
                # Part of the line is no greeting: the normal text to speech,
                # with its retries and fallback voices, says it instead.
                line.failed = True
                logger.warning("opening line synthesis failed", exc_info=data.error)
        except asyncio.CancelledError:
            raise
        except Exception:
            line.failed = True
            logger.warning("opening line synthesis failed", exc_info=True)
        finally:
            line.finish()

    def audio_for(self, text: str) -> AsyncIterator[rtc.AudioFrame] | None:
        """Audio for ``text`` if it is a line being prepared, else None.
        Claims the opening: lines not known yet are never synthesized."""
        self._claimed = True
        line = next((line for line in self._lines if line.text == text), None)
        if line is None or (line.done and (line.failed or not line.frames)):
            return None
        return self._replay(line)

    async def _replay(self, line: _Line) -> AsyncIterator[rtc.AudioFrame]:
        sent = 0
        while sent < len(line.frames) or not line.done:
            if sent < len(line.frames):
                yield line.frames[sent]
                sent += 1
            else:
                line.changed.clear()
                await line.changed.wait()
        if sent:
            # A voice that fails mid-line once playing would also cut a
            # normal say short: nothing to redo without repeating words.
            if line.failed:
                self.cut_short.add(line.text)
            return
        # The early synthesis ended without audio: say the line anyway.
        task, data = self._synthesize(line.text)
        try:
            async for frame in data.audio_ch:
                yield frame
            if data.error is not None:
                self.cut_short.add(line.text)
        finally:
            await utils.aio.cancel_and_wait(task)

    async def aclose(self) -> None:
        """Stop a synthesis still running. Audio already prepared stays for
        a replay in progress."""
        self._claimed = True
        if self._task is not None:
            await utils.aio.cancel_and_wait(self._task)


__all__ = ["OpeningAudio"]
