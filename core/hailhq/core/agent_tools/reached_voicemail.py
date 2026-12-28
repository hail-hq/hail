"""reached_voicemail: tell Hail the call reached a voicemail box.

Not in ``all_tools()``, which feeds the names a customer may allow-list.
``call_tools()`` includes it, and ``on_every_call`` keeps it on calls Hail
places: only those get the voicebot's ``voicemail`` handle (``needs``).

The model only says that a box answered, in any language, and which key a
menu names for leaving a message. Whether a message is left is the call's
``leave_voicemail`` setting (the agent's, or the one call's), never the
model's choice. The voicebot does the timing: it presses the key, waits for
the tone (a tone is never transcribed), then lets the agent speak. With the
setting off, it hangs up and records the call as voicemail reached.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from hailhq.core.agent_tools.send_dtmf import MAX_DIGITS, normalize_digits
from hailhq.core.agent_tools.spec import Refusal, ToolContext, ToolSpec
from sqlalchemy.ext.asyncio import AsyncSession

NAME = "reached_voicemail"

logger = logging.getLogger("hailhq.core.agent_tools")


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


async def _execute(ctx: ToolContext, args: dict[str, Any]) -> str | None:
    """Returns None when the call ends without a message (no reply turn),
    else the note that starts the message turn."""
    if ctx.voicemail is None:
        return Refusal("This call cannot leave a voicemail.")
    raw = args.get("key")
    key = None
    if raw not in (None, ""):
        key = normalize_digits(raw)
        if key is None:
            # The type and length only, never the value (as for send_dtmf).
            logger.warning(
                "call_id=%s reached_voicemail rejected key type=%s length=%s",
                ctx.call_id,
                type(raw).__name__,
                len(raw) if isinstance(raw, (str, list)) else "-",
            )
            return Refusal(
                "The key can only hold the digits zero through nine, star, "
                f"pound, or the letters A through D, up to {MAX_DIGITS}."
            )
    return await ctx.voicemail(key)


SPEC = ToolSpec(
    name=NAME,
    description=(
        "Use when this call reaches a voicemail box: a recording that asks "
        "for a message, a tone, or your phone number, or a phone menu option "
        "for leaving a message. "
        "When a menu names a key for leaving a message, pass it as key "
        "instead of pressing it yourself. Hail does the rest, as the call "
        "is set up: it presses the key, waits for the tone and asks you for "
        "your message, or it hangs up. Use it alone: no other tool in the "
        "same reply, and no words before it. Never say this tool's name aloud."
    ),
    parameters={
        "type": "object",
        "properties": {
            "key": {
                "type": "string",
                "description": (
                    "The key a menu names for leaving a message, e.g. '2'. "
                    "Leave it out when there is none."
                ),
            },
        },
        "required": [],
    },
    risk_tier="session_control",
    is_available=_always,
    execute=_execute,
    # Nothing is said before it, and the mailbox greeting can still play
    # while it waits for the tone: that sound must not cancel it.
    waits_for_speech=False,
    uninterruptible=True,
    on_every_call=True,
    needs=frozenset({"voicemail"}),
)

__all__ = ["NAME", "SPEC"]
