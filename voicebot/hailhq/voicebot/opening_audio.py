"""The outbound opening line, synthesized while answering machine detection
runs, so the greeting starts the moment a person is confirmed.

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


class OpeningAudio:
    """One opening line, synthesized ahead of the greeting.

    ``start`` waits for the line (after the answer, see the caller), then
    synthesizes it. ``audio_for`` returns the frames for that exact line,
    including frames still arriving, or None to synthesize it as usual.
    A synthesis that fails before it is played leaves the line to the normal
    text to speech; one that ends without audio is redone at play time.
    """

    def __init__(self, session: AgentSession, agent: Agent) -> None:
        self._session = session
        self._agent = agent
        self._text: str | None = None
        self._frames: list[rtc.AudioFrame] = []
        self._done = False
        self._failed = False
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._claimed = False

    def start(self, line: Callable[[], Awaitable[str | None]]) -> None:
        if getattr(self._session, "tts", None) is None or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(line), name="opening_audio")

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

    async def _run(self, line: Callable[[], Awaitable[str | None]]) -> None:
        try:
            text = await line()
            if not text or self._claimed:
                return
            self._text = text
            task, data = self._synthesize(text)
            try:
                async for frame in data.audio_ch:
                    self._frames.append(frame)
                    self._changed.set()
            finally:
                await utils.aio.cancel_and_wait(task)
            if data.error is not None:
                # Part of the line is no greeting: the normal text to speech,
                # with its retries and fallback voices, says it instead.
                self._failed = True
                logger.warning("opening line synthesis failed", exc_info=data.error)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._failed = True
            logger.warning("opening line synthesis failed", exc_info=True)
        finally:
            self._done = True
            self._changed.set()

    def audio_for(self, text: str) -> AsyncIterator[rtc.AudioFrame] | None:
        """Audio for ``text`` if this is the line being prepared, else None.
        Claims the opening: a line not started yet is never synthesized."""
        self._claimed = True
        if self._text != text or (self._done and (self._failed or not self._frames)):
            return None
        return self._replay(text)

    async def _replay(self, text: str) -> AsyncIterator[rtc.AudioFrame]:
        sent = 0
        while sent < len(self._frames) or not self._done:
            if sent < len(self._frames):
                yield self._frames[sent]
                sent += 1
            else:
                self._changed.clear()
                await self._changed.wait()
        if sent:
            # A voice that fails mid-line once playing would also cut a
            # normal say short: nothing to redo without repeating words.
            return
        # The early synthesis ended without audio: say the line anyway.
        task, data = self._synthesize(text)
        try:
            async for frame in data.audio_ch:
                yield frame
        finally:
            await utils.aio.cancel_and_wait(task)

    async def aclose(self) -> None:
        """Stop a synthesis still running. Audio already prepared stays for
        a replay in progress."""
        self._claimed = True
        if self._task is not None:
            await utils.aio.cancel_and_wait(self._task)


__all__ = ["OpeningAudio"]
