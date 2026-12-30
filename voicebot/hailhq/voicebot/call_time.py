"""The call's time limit while it runs: one deadline, a soft end, and the
extend_call tool's handle.

``CallLimit`` holds the deadline the time-limit goodbye
(``agent.soft_cap_announce_and_hangup``) waits for. ``extend_call`` moves
it later after the API approved and held the added minutes; it never moves
earlier, so a timer that wakes before the new deadline just sleeps again.

``warn_before_end`` gives the agent a private note shortly before the
deadline (``soft_end_lead_seconds``): finish the task, confirm the outcome
details, or add time. The note goes in with ``session.generate_reply
(instructions=...)``. LiveKit sends per-turn instructions as the last user
message (``convert_mid_conversation_instructions``), so the model request
never ends on an assistant turn, and they are not kept in the chat history,
so the note asks the model to act in that reply. It waits for a pause, so
it never talks over the other person.

The note also comes while a phone menu or its queue plays, before any
person answered: a queue can be longer than the limit, and only the agent
knows whether the wait is worth more minutes. The agent has no voice there,
so the note asks for nothing but the added time. The next announcement can
cut that turn off, so it is sent again at the next pause.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from hailhq.core.agent_tools.extend_call import NAME as EXTEND_TOOL
from hailhq.core.call_limits import (
    EXTEND_MAX_TOTAL_SECONDS,
    default_call_limit_seconds,
    duration_words,
    soft_end_lead_seconds,
)

logger = logging.getLogger("hailhq.voicebot")

# How long both sides must be quiet before the note goes in.
PAUSE_SECONDS = 1.0
_POLL_SECONDS = 0.2
# Closer to the end than this, the note is skipped: the goodbye is next.
SOFT_END_MIN_SECONDS = 10.0
# In a menu, the note is given up after this many failed model requests.
MENU_NOTE_FAILURES = 3


def call_limit_seconds(metadata: dict[str, Any]) -> int:
    """Every call has a time limit: the call's own when it is a positive
    number, else :func:`default_call_limit_seconds`. So a hold or a silent
    line always ends, at the latest at the limit."""
    value = metadata.get("max_duration_seconds")
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return int(value) if number and value > 0 else default_call_limit_seconds()


class CallLimit:
    """The call's time limit, counted from when the worker armed it
    (:meth:`arm`). Built before the tools, which need it, and armed where
    the call's time starts to count."""

    def __init__(self, seconds: int, bridge_state: dict[str, Any]) -> None:
        self._loop = asyncio.get_running_loop()
        self._start = self._loop.time()
        self.base_seconds = seconds
        self.limit_seconds = seconds
        self._bridge_state = bridge_state
        self._moved = asyncio.Event()

    def arm(self) -> None:
        """Start counting now."""
        self._start = self._loop.time()

    def seconds_left(self) -> float:
        return self._start + self.limit_seconds - self._loop.time()

    def set_limit(self, seconds: int) -> None:
        """Move the deadline to ``seconds`` from the start. Never earlier."""
        if seconds <= self.limit_seconds:
            return
        self.limit_seconds = seconds
        moved, self._moved = self._moved, asyncio.Event()
        moved.set()

    def blocked(self) -> str | None:
        """Why time cannot be added now: ``"ending"`` once the goodbye or any
        other hang-up started, ``"handover"`` while a handover contact is on
        the line (their own limit applies then), ``"transferred"`` for the
        rest of the call once a handover dial started (the API refuses then:
        the call's hold also pays for the contact's line). None when it
        can."""
        state = self._bridge_state
        if state.get("soft_cap_fired") or state.get("ending"):
            return "ending"
        if state.get("picked_up") or state.get("connected"):
            return "handover"
        if state.get("attempt"):
            return "transferred"
        return None

    def handover_connected(self) -> bool:
        """A contact answered and passed the settle check (a leg that hangs
        up during it gives the caller back)."""
        state = self._bridge_state
        return bool(state.get("connected")) and not state.get("settling")

    def can_extend(self) -> bool:
        # The API refuses less than a minute more (routes/internal/call_time).
        left = self.base_seconds + EXTEND_MAX_TOTAL_SECONDS - self.limit_seconds
        return self.blocked() is None and left >= 60

    async def wait_until_left(self, seconds: float) -> None:
        """Return once at most ``seconds`` are left."""
        while (wait := self.seconds_left() - seconds) > 0:
            await asyncio.sleep(wait)

    async def wait_moved(self) -> None:
        """Return once the deadline moves (an extension)."""
        await self._moved.wait()


def menu_end_note(seconds_left: float) -> str:
    """The private note shortly before the time limit while a phone menu or
    its queue plays. Only for a call that can be extended."""
    return (
        "Private note for you: this call reaches its time limit in about "
        f"{duration_words(seconds_left)}, and no person has answered yet. Act "
        "on it in this reply. If you are waiting in a queue, or still getting "
        f"closer to a person or to what you called for, use {EXTEND_TOOL} now, "
        "with enough minutes for the wait they announced and the conversation "
        "after it. If the same menu only repeats and leads nowhere, do not "
        "add time. Press no key and do not end the call because of this note."
    )


def soft_end_note(seconds_left: float, can_extend: bool) -> str:
    """The private note shortly before the time limit."""
    head = (
        "Private note for you, never read it out: this call reaches its time "
        f"limit in about {duration_words(seconds_left)}"
    )
    confirm = (
        "confirm any outcome details you still need, such as a reference or "
        "case number, amounts, and dates."
    )
    if can_extend:
        return (
            f"{head}. Act on it in this reply. Finish the task in the time "
            f"left and {confirm} If you need more time, use {EXTEND_TOOL}: "
            "ask the other person how much time they need, or decide "
            "yourself. If they asked you to wait, do not interrupt them: use "
            f"{EXTEND_TOOL} if needed and say nothing."
        )
    return (
        f"{head} and cannot be extended. Act on it in this reply. Finish the "
        f"task now and {confirm} If they asked you to wait, say only that "
        "the call has to end soon."
    )


def _quiet(session: Any) -> bool:
    return getattr(session, "user_state", None) != "speaking" and getattr(
        session, "agent_state", None
    ) in ("listening", "idle")


async def _wait_for_pause(
    session: Any, limit: CallLimit, ready: Callable[[], bool]
) -> bool:
    """True once the agent may speak and both sides were quiet for
    ``PAUSE_SECONDS``. False when no pause came before the end, or the
    deadline moved meanwhile (the caller then waits for the new lead)."""
    quiet_for = 0.0
    deadline = limit.limit_seconds
    while limit.seconds_left() > SOFT_END_MIN_SECONDS:
        if limit.limit_seconds != deadline:
            return False
        blocked = limit.blocked()
        # Ending, or a contact answered: the handover limit runs the call
        # from here.
        if blocked == "ending" or limit.handover_connected():
            return False
        # A contact picked up but is not connected yet: wait, the caller may
        # come back (a silent mailbox, a line that hangs up at once).
        if blocked != "handover" and ready() and _quiet(session):
            quiet_for += _POLL_SECONDS
            if quiet_for >= PAUSE_SECONDS:
                return True
        else:
            quiet_for = 0.0
        await asyncio.sleep(_POLL_SECONDS)
    return False


async def warn_before_end(
    session: Any,
    limit: CallLimit,
    call_id: UUID,
    *,
    has_extend_tool: bool,
    ready: Callable[[], bool],
    in_menu: Callable[[], bool] = lambda: False,
) -> None:
    """Send the soft-end note once per deadline. Cancelled at shutdown.

    ``in_menu``: a phone menu or its queue plays and no person answered yet
    (:func:`menu_end_note`)."""
    menu_told = False

    def can_note() -> bool:
        if not ready():
            return False
        # In a menu only the added time is left to ask for, once. A person
        # who answers later still gets the usual note.
        return not in_menu() or (
            not menu_told and has_extend_tool and limit.can_extend()
        )

    lead = soft_end_lead_seconds(limit.limit_seconds)
    while True:
        await limit.wait_until_left(lead)
        moved = asyncio.ensure_future(limit.wait_moved())
        try:
            deadline = limit.limit_seconds
            menu_told, failed = False, 0
            while limit.limit_seconds == deadline and await _wait_for_pause(
                session, limit, can_note
            ):
                left = limit.seconds_left()
                logger.info("call_id=%s %.0fs left, soft-end note sent", call_id, left)
                if not in_menu():
                    session.generate_reply(
                        instructions=soft_end_note(
                            left, has_extend_tool and limit.can_extend()
                        )
                    )
                    break
                handle = session.generate_reply(instructions=menu_end_note(left))
                await handle
                # The next announcement can cut that turn off: then again at
                # the next pause.
                if handle.interrupted:
                    continue
                failed += handle.exception() is not None
                menu_told = handle.exception() is None or failed >= MENU_NOTE_FAILURES
            await moved
        finally:
            moved.cancel()
        # After an extension, warn again before the new deadline, but not at
        # once: at most half of the time now left.
        lead = soft_end_lead_seconds(limit.limit_seconds, limit.seconds_left())


__all__ = [
    "PAUSE_SECONDS",
    "SOFT_END_MIN_SECONDS",
    "CallLimit",
    "menu_end_note",
    "soft_end_note",
    "warn_before_end",
]
