"""Move a running call into another language, when the person asks for it.

A call listens for one language: recognition in one language hears it
better than recognition that listens for many
(``hailhq.voicebot.call_languages``). Asked for another one, the call gets a
recognizer, a way to tell the end of a turn and a voice for that language,
picked as for a call that starts in it (``pipeline.call_recognizer``,
``pipeline.build_tts``), so a workspace's own providers and their fallbacks
count the same.

The recognizer is a new one, never the running one with a new option: an
option change closes its connection first, half of the languages need the
other provider, and a wrapper of two recognizers has no such option. LiveKit
hands the live audio to a new recognizer at once and keeps it until the new
connection is open (``Agent.update_options``), so nothing said meanwhile is
lost.
https://docs.livekit.io/agents/build/nodes/

Everything that can fail is tried first: the voice is made and the new
recognizer opens once on a moment of silence. Until both worked the call is
as it was, and a failure after that puts the old parts back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from hailhq.core.agent_tools.spec import LanguageAnswer
from hailhq.voicebot.call_languages import CallVoices, provider_leaves
from hailhq.voicebot.pipeline import ProviderKeyError, Recognizer, stt_takes_keyterms
from livekit import rtc
from livekit.agents import APIConnectOptions
from livekit.agents import stt as agents_stt

logger = logging.getLogger("hailhq.voicebot")

# The longest the person waits for the new voice and recognizer, both made
# at the same time.
SWITCH_SECONDS = 4.0
# The longest the change waits for the person to finish what they are saying:
# words still being recognized stay with the old recognizer.
QUIET_SECONDS = 2.0
# How long after they last spoke the old recognizer gets to send their last
# words, also when they fell silent while the new parts were made.
LAST_WORDS_SECONDS = 0.5
_RATE = 16000


async def opens(stt: agents_stt.STT, seconds: float = SWITCH_SECONDS) -> bool:
    """Whether ``stt`` takes audio now: a wrong model for the language, a
    refused key or a provider that is down shows when it connects, not when
    it is made. With a fallback, one of the two is enough."""
    each = provider_leaves(stt, "_stt_instances")
    return any(await asyncio.gather(*(_opens(s, seconds) for s in each)))


async def _opens(stt: agents_stt.STT, seconds: float) -> bool:
    frame = rtc.AudioFrame(
        data=bytes(_RATE // 10 * 2),
        sample_rate=_RATE,
        num_channels=1,
        samples_per_channel=_RATE // 10,
    )
    stream = stt.stream(conn_options=APIConnectOptions(max_retry=0, timeout=seconds))
    try:
        async with asyncio.timeout(seconds):
            stream.push_frame(frame)
            stream.flush()
            stream.end_input()
            # A recognizer reports the audio it sent once it is connected.
            # One that ends with no report took it too.
            async for _ in stream:
                break
        return True
    except Exception as exc:
        logger.warning("recognizer did not open (%s)", type(exc).__name__)
        return False
    finally:
        with contextlib.suppress(Exception):
            await stream.aclose()


class LanguageSwitch:
    """One call's ``ToolContext.switch_language``."""

    def __init__(
        self,
        session: Any,
        voices: CallVoices,
        *,
        recognizer: Callable[[str], Recognizer],
        speaks: Callable[[str], bool],
    ) -> None:
        self._session = session
        self._voices = voices
        self._build = recognizer
        self._speaks = speaks
        # The running agent, and what names the new language in its
        # instructions. Set once the agent is made, before any tool runs.
        self.agent: Any = None
        self.on_switched: Callable[[str], Awaitable[object]] | None = None
        # The call follows the person into other languages: its recognizer
        # hears them all, so for those only the voice changes. Another
        # language takes its own recognizer, and the following ends.
        self.follows = False
        # Names to listen for (the person's own), given to each recognizer
        # that takes them.
        self.keyterms: list[str] = []
        # Per language: its recognizer. The call's own one stays with the
        # session, which closes it.
        self._recognizers: dict[str, Recognizer] = {}
        self._made: list[agents_stt.STT] = []
        self._one_at_a_time = asyncio.Lock()
        # When the person was last heard speaking during a change (loop time).
        self._spoke_at = float("-inf")

    async def __call__(self, code: str) -> LanguageAnswer:
        async with self._one_at_a_time:
            try:
                return await self._switch(code)
            except Exception:
                logger.warning("language not switched to %s", code, exc_info=True)
                return "failed"

    async def _switch(self, code: str) -> LanguageAnswer:
        voices = self._voices
        if code == voices.current:
            return "switched"
        if code != voices.configured and not self._speaks(code):
            return "unsupported"
        if self.follows and code in voices.allowed:
            voice = await voices.asked_for(code, SWITCH_SECONDS)
            if voice is None or not voices.move(self.agent, code, only=False):
                return "failed"
            return "switched"
        now = self._recognizers.setdefault(
            voices.current,
            Recognizer(self._session.stt, self._session.turn_detection),
        )
        try:
            new, fresh = self._recognizer(code)
        except ProviderKeyError as exc:
            # The workspace's own provider does not hear it, with no fallback.
            logger.info("no recognizer for language %s: %s", code, exc)
            return "unsupported"
        listening = asyncio.create_task(self._note_speech())
        try:
            voice, heard = await asyncio.gather(
                voices.asked_for(code, SWITCH_SECONDS), opens(new.stt)
            )
        finally:
            listening.cancel()
        if voice is None or not heard:
            if fresh:
                await self._forget(code)
            return "failed"
        await self._until_quiet()
        spoke, allowed = voices.current, voices.allowed
        if not voices.move(self.agent, code, only=True):
            return "failed"
        try:
            self._listen(new)
        except Exception:
            logger.warning("recognizer not changed to %s", code, exc_info=True)
            voices.move(self.agent, spoke, only=True)
            voices.allowed = allowed
            self._listen(now)
            return "failed"
        self.follows = False
        logger.info("call switched from %s to %s", spoke, code)
        if self.on_switched is not None:
            try:
                await self.on_switched(code)
            except Exception:
                # The tool's answer names the language too.
                logger.warning("instructions kept the old language", exc_info=True)
        return "switched"

    def _recognizer(self, code: str) -> tuple[Recognizer, bool]:
        """The recognizer for ``code``, and whether it was made now."""
        if code in self._recognizers:
            return self._recognizers[code], False
        made = self._build(code)
        self._recognizers[code] = made
        self._made.append(made.stt)
        return made, True

    async def _forget(self, code: str) -> None:
        stt = self._recognizers.pop(code).stt
        self._made.remove(stt)
        with contextlib.suppress(Exception):
            await stt.aclose()

    def _listen(self, recognizer: Recognizer) -> None:
        # LiveKit hands the session's names to each new recognizer, and some
        # models refuse them: off before the change, and on again after it.
        if self.keyterms:
            self._session.update_options(keyterms=[])
        self.agent.update_options(stt=recognizer.stt)
        self._session.update_options(turn_detection=recognizer.turn_detection)
        if self.keyterms and stt_takes_keyterms(recognizer.stt):
            self._session.update_options(keyterms=self.keyterms)

    def _speaking(self) -> bool:
        speaking = self._session.user_state == "speaking"
        if speaking:
            self._spoke_at = asyncio.get_running_loop().time()
        return speaking

    async def _note_speech(self) -> None:
        """Keep ``_spoke_at`` while the new voice and recognizer are made."""
        while True:
            self._speaking()
            await asyncio.sleep(0.05)

    async def _until_quiet(self) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + QUIET_SECONDS
        while True:
            if self._speaking():
                if loop.time() >= end:
                    return
            elif loop.time() - self._spoke_at >= LAST_WORDS_SECONDS:
                return
            await asyncio.sleep(0.05)

    async def aclose(self) -> None:
        """Close the recognizers made here."""
        for stt in self._made:
            with contextlib.suppress(Exception):
                await stt.aclose()
        self._made.clear()


__all__ = ["LanguageSwitch", "opens"]
