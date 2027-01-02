"""send_dtmf — press keypad digits on the live call.

session_control tier: purely local (the voicebot's ``send_dtmf`` handle),
no API call, affects only its own call. The voicebot wrapper waits for the
agent's pre-tool speech to finish playing so tones never go out over TTS.

LiveKit's own ``send_dtmf_events`` tool only exists after AMD returns a
``machine-ivr`` verdict (``AMD._run`` force-disables session-level
``ivr_detection`` and owns the IVR lifecycle), so a phone tree reached
mid-call would otherwise be unpressable. This tool is always available and
inherits the registry's allowlist, availability gate, failure wrapper, and
``tool_call`` event logging.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from hailhq.core.agent_tools.spec import Refusal, ToolContext, ToolSpec
from sqlalchemy.ext.asyncio import AsyncSession

# RFC 4733 named telephone events: digits 0-9 map to their own value, then
# `*`, `#`, and the rarely-used A-D tones.
DTMF_CODES: dict[str, int] = {
    **{str(d): d for d in range(10)},
    "*": 10,
    "#": 11,
    "A": 12,
    "B": 13,
    "C": 14,
    "D": 15,
}

# Matches LiveKit's DEFAULT_DTMF_PUBLISH_DELAY.
DIGIT_DELAY_SECONDS = 0.3

MAX_DIGITS = 32

# What the model hears when a press fails. The second one is for a press that
# stopped part way: the menu already has the first keys, so keying them all
# in again would give it a wrong number. Never which keys went out.
PRESS_FAILED = "The keys did not go through."
PRESS_CUT_SHORT = (
    "Only some of the keys went through, so the menu may hold part of the "
    "number. Do not press them all again until the menu asks again."
)

logger = logging.getLogger("hailhq.core.agent_tools")


def normalize_digits(raw: Any) -> str | None:
    """Uppercase + validate ``raw``; ``None`` when it is not a sendable string."""
    if not isinstance(raw, str):
        return None
    digits = raw.strip().upper()
    if not digits or len(digits) > MAX_DIGITS:
        return None
    if any(ch not in DTMF_CODES for ch in digits):
        return None
    return digits


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


async def _execute(ctx: ToolContext, args: dict[str, Any]) -> str:
    if ctx.send_dtmf is None:
        return Refusal("I can't press any keys on this call right now.")
    raw = args.get("digits")
    digits = normalize_digits(raw)
    if digits is None:
        # Load-bearing for diagnosis: a rejected argument and a published
        # tone that never reaches the trunk look identical from the outside
        # (silent call, one tool_call event). The type and length tell them
        # apart (an LLM sending 2 instead of "2" lands here). Never the
        # value: it can be an account number or a code.
        logger.warning(
            "call_id=%s send_dtmf rejected argument type=%s length=%s",
            ctx.call_id,
            type(raw).__name__,
            len(raw) if isinstance(raw, (str, list)) else "-",
        )
        return Refusal(
            "I can only press the digits zero through nine, star, pound, or "
            f"the letters A through D, up to {MAX_DIGITS} at a time."
        )
    logger.info("call_id=%s send_dtmf publishing %d digit(s)", ctx.call_id, len(digits))
    for index, digit in enumerate(digits):
        if index:
            await asyncio.sleep(DIGIT_DELAY_SECONDS)
        try:
            await ctx.send_dtmf(digit)
        except Exception as exc:
            # A refusal, not a raise: the call event then says the press
            # failed (ok false). A raise leaves its result unknown, and the
            # event read as if the keys went out. The error's type and how
            # many keys went out first, never a key.
            logger.warning(
                "call_id=%s send_dtmf failed after %d of %d digit(s) (%s)",
                ctx.call_id,
                index,
                len(digits),
                type(exc).__name__,
            )
            return Refusal(PRESS_CUT_SHORT if index else PRESS_FAILED)
    logger.info("call_id=%s send_dtmf published %d digit(s)", ctx.call_id, len(digits))
    return "Done, I pressed those keys."


SPEC = ToolSpec(
    name="send_dtmf",
    description=(
        "Press keypad digits on this phone call — use it to answer an "
        "automated menu, enter an extension, or type a code. Pass the digits "
        "in the order they should be pressed, e.g. '1' or '4321#'. Allowed "
        "characters: 0-9, *, #, and the rarely-needed A-D tones."
    ),
    parameters={
        "type": "object",
        "properties": {
            "digits": {
                "type": "string",
                "description": "Digits to press in order, e.g. '123#'.",
            }
        },
        "required": ["digits"],
    },
    risk_tier="session_control",
    is_available=_always,
    execute=_execute,
    on_every_call=True,
)

# Tools that press keypad keys: Hail's own, LiveKit's send_dtmf_events
# (from its phone menu support), and reached_voicemail (the key a menu names
# for leaving a message). Their keys can spell an account number or a code,
# one key at a time too, so no Hail log line or call event keeps which keys
# (LLM traces keep the model's messages, as for the rest of the prompt).
KEYPAD_TOOLS = frozenset({SPEC.name, "send_dtmf_events", "reached_voicemail"})


def key_count(args: Any) -> int:
    """How many keys a keypad tool's arguments press: ``digits`` for Hail's
    tool, ``key`` for reached_voicemail, the ``events`` list for LiveKit's.
    Never the keys themselves. 0 when the arguments press nothing: a value
    the tool refuses (see :func:`normalize_digits`), or arguments that are
    not an object."""
    if not isinstance(args, dict):
        return 0
    digits = normalize_digits(args.get("digits", args.get("key")))
    if digits is not None:
        return len(digits)
    events = args.get("events")
    if (
        isinstance(events, list)
        and events
        and all(isinstance(e, str) and e in DTMF_CODES for e in events)
    ):
        return len(events)
    return 0


__all__ = [
    "DIGIT_DELAY_SECONDS",
    "DTMF_CODES",
    "KEYPAD_TOOLS",
    "MAX_DIGITS",
    "PRESS_CUT_SHORT",
    "PRESS_FAILED",
    "SPEC",
    "key_count",
    "normalize_digits",
]
