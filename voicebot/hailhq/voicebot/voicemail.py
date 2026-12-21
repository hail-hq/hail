"""Leave a voicemail on a call Hail placed, or hang up on it.

The agent's own model decides from its instructions (``reached_voicemail``,
in core's agent tools). This module does the timing. A voicemail box records
after a tone, and a tone is never transcribed, so no turn ever follows it:
the agent would wait in silence until the box hangs up. Instead, once the
model chose to leave a message, the handle presses the key a menu named for
it, waits until the line has been quiet for LiveKit's machine silence
threshold (the quiet after the tone), says the AI notice when nothing has
been said yet, and returns the note that makes the next reply the message.
https://docs.livekit.io/telephony/features/answering-machine-detection/
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from hailhq.core.agent_tools.send_dtmf import DIGIT_DELAY_SECONDS
from hailhq.core.prompts import voicemail_recording_note
from livekit.agents.voice.amd.classifier import MACHINE_SILENCE_THRESHOLD

logger = logging.getLogger("hailhq.voicebot")

# How often the quiet wait reads the other side's speech state.
_POLL_SECONDS = 0.1


async def wait_for_quiet(
    speaking: Callable[[], bool],
    quiet_seconds: float = MACHINE_SILENCE_THRESHOLD,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Return once ``speaking()`` has been False for ``quiet_seconds`` in a
    row. A recording that talks again (a second prompt after the key) starts
    the count over. No upper bound: the call's time limit and the box's own
    hang-up end a line that never goes quiet."""
    quiet_since = clock()
    while True:
        now = clock()
        if speaking():
            quiet_since = now
        elif now - quiet_since >= quiet_seconds:
            return
        await sleep(_POLL_SECONDS)


class Voicemail:
    """The ``voicemail`` handle of a call Hail placed (``ToolContext``).

    ``decided`` turns True once the model chose. ``waiting`` is True from a
    voicemail verdict until the box records: the agent stays silent and
    answers no turn (``SpeechSanitizingAgent``). ``introduced`` is set once
    the call's opening was said, so the AI notice is not said twice.
    """

    def __init__(
        self,
        *,
        call_id: UUID,
        speaking: Callable[[], bool],
        send_dtmf: Callable[[str], Awaitable[None]],
        leave_menu: Callable[[], Awaitable[None]],
        say: Callable[[str], Awaitable[None]],
        notice: Callable[[], str | None],
        hang_up: Callable[[], Awaitable[None]],
        mark_left: Callable[[], None],
    ) -> None:
        self.call_id = call_id
        self._speaking = speaking
        self._send_dtmf = send_dtmf
        self._leave_menu = leave_menu
        self._say = say
        self._notice = notice
        self._hang_up = hang_up
        self._mark_left = mark_left
        self.decided = False
        self.waiting = False
        self.introduced = False

    async def __call__(self, leave: bool, key: str | None) -> str | None:
        if self.decided:
            # A second choice for the same box: the first one stands.
            return None
        self.decided = True
        if not leave:
            logger.info("call_id=%s voicemail reached, no message", self.call_id)
            self.waiting = True
            await self._hang_up()
            return None
        self.waiting = True
        try:
            # Recorded prompts are no longer a phone menu to classify: a
            # "leave your message after the tone" would hang up.
            await self._leave_menu()
            if key:
                logger.info("call_id=%s voicemail key %r", self.call_id, key)
                for index, digit in enumerate(key):
                    if index:
                        await asyncio.sleep(DIGIT_DELAY_SECONDS)
                    await self._send_dtmf(digit)
            await wait_for_quiet(self._speaking)
            self._mark_left()
            notice = None if self.introduced else self._notice()
            self.introduced = True
        finally:
            self.waiting = False
        if notice:
            await self._say(notice)
        logger.info("call_id=%s voicemail recording, leaving a message", self.call_id)
        return voicemail_recording_note(introduced=bool(notice))


__all__ = ["Voicemail", "wait_for_quiet"]
