"""switch_language: speak another language from now on, when asked.

Not in ``all_tools()``: no ``tools`` list turns it off, so every call can do
it, in any language its speech recognition and voices handle. It is apart
from ``follow_caller_language``, which listens for many languages at once: a
call listens for one language at a time, and this changes which one. The
voicebot's handle does the work
(``voicebot/hailhq/voicebot/language_switch.py``).
"""

from __future__ import annotations

import uuid
from typing import Any

from hailhq.core.agent_tools.spec import NO_CALL, Refusal, ToolContext, ToolSpec
from hailhq.core.languages import SUPPORTED_LANGUAGES
from sqlalchemy.ext.asyncio import AsyncSession

NAME = "switch_language"

NOT_SUPPORTED = Refusal(
    "Nothing changed: that language is not supported on this call. Say so in "
    "one sentence, in the language you have been speaking, then go on in it."
)
NOT_NOW = Refusal(
    "Nothing changed: the switch did not work just now. Say so in one "
    "sentence, in the language you have been speaking, then go on in it."
)

# Codes a model may write for a language Hail has under another code.
_SAME_LANGUAGE = {"nb": "no", "nn": "no", "fil": "tl", "iw": "he", "cmn": "zh"}


def language_code(asked: str) -> str | None:
    """The Hail language of a BCP-47 code ("pt-BR" is ``pt``), or None when
    Hail does not speak it."""
    code = asked.strip().lower().replace("_", "-").split("-")[0]
    code = _SAME_LANGUAGE.get(code, code)
    return code if code in SUPPORTED_LANGUAGES else None


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    return True


async def _execute(ctx: ToolContext, args: dict[str, Any]) -> str:
    if ctx.switch_language is None:
        return NO_CALL
    code = language_code(str(args.get("language") or ""))
    if code is None:
        return NOT_SUPPORTED
    answer = await ctx.switch_language(code)
    if answer == "unsupported":
        return NOT_SUPPORTED
    if answer == "failed":
        return NOT_NOW
    name = SUPPORTED_LANGUAGES[code].name
    return (
        f"You now hear and speak {name} on this call. Answer in {name} from "
        "this reply on, until they ask for another language."
    )


SPEC = ToolSpec(
    name=NAME,
    description=(
        "Change the language you hear and speak on this call. Use it when the "
        "person asks you to speak another language, or asks if you can, for "
        "any language: it tells you whether that language is supported. Call "
        "it before you say anything in that language. Not for a few foreign "
        "words or a name. Never say this tool's name aloud."
    ),
    parameters={
        "type": "object",
        "properties": {
            "language": {
                "type": "string",
                "description": (
                    "The language they asked for, as its ISO 639-1 code, such "
                    "as fr for French."
                ),
            }
        },
        "required": ["language"],
    },
    risk_tier="session_control",
    is_available=_always,
    execute=_execute,
    on_every_call=True,
    needs=frozenset({"switch_language"}),
    # Words said while it changes are kept; the reply after it can be
    # interrupted as any other.
    uninterruptible=True,
    held_only_while_running=True,
)
