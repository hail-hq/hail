"""Calls whose instructions allow more than one language.

A call has one configured language, and speech recognition starts in it.
When the agent's instructions also tell it to speak other languages ("answer
in Chinese; if the caller speaks English, answer in English"), the call
follows the person into them, within what the call's speech recognition and
voice can do:

1. The agent's own model never sees this step: a house checker reads the
   instructions and the opening line once, at the start of the call, and
   names the languages they allow (``read_languages``). It runs beside the
   opening and fails open to the one configured language.
2. Deepgram Nova-3 recognizes 55 languages in one stream with
   ``language=multi`` and tags each transcript with its language. The call
   switches to it only when every recognizer of the call is Nova-3.
   https://developers.deepgram.com/docs/nova-3-language-prompting
3. Only languages every voice of the call speaks are offered
   (``hailhq.core.languages``). Each transcript's language sets the voice's
   language, so a reply in that language is spoken with the right settings.
4. The agent's language section then names those languages
   (``hailhq.core.prompts.call_language_section``).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any, get_args

from hailhq.core.languages import (
    SUPPORTED_LANGUAGES,
    Language,
    elevenlabs_language,
    xai_language,
)
from hailhq.voicebot.classify import (
    CLASSIFIER_REQUEST_TIMEOUT_SECONDS,
    CLASSIFY_TIMEOUT_SECONDS,
)
from hailhq.voicebot.spell import WithoutSpellTags
from livekit.agents import APIConnectOptions
from livekit.agents import stt as agents_stt
from livekit.agents import tts as agents_tts
from livekit.agents.llm import LLM, ChatContext, function_tool
from livekit.plugins import assemblyai as assemblyai_plugin
from livekit.plugins import cartesia as cartesia_plugin
from livekit.plugins import deepgram as deepgram_plugin
from livekit.plugins import elevenlabs as elevenlabs_plugin
from livekit.plugins import google as google_plugin
from livekit.plugins import xai as xai_plugin

logger = logging.getLogger("hailhq.voicebot")

# Deepgram's one-stream mode for many languages (Nova-3 only).
MULTI = "multi"

READ_LANGUAGES_PROMPT = """\
You read the setup of an AI phone agent: its instructions and the first line \
it says. Save every language the agent is told or allowed to speak with the \
person on the line, the one it should start in first. Count a language when \
the instructions name it for speaking, including one the agent may switch \
to when the person prefers it, and count the language the first line is \
written in. Do not count a language mentioned for another reason (a \
product, a place, a person's background). With no language named, save only \
the language the instructions are written in. Set any_language to true only \
when the instructions let the agent answer in whatever language the person \
uses, with no fixed list of languages."""


async def read_languages(
    llm: LLM, instructions: str | None, opening: str | None
) -> list[str] | None:
    """The languages the agent's setup allows, the starting one first (all of
    Hail's languages when it may answer in any), or None when the checker
    saved none. Provider errors and timeouts raise:
    the caller keeps the configured language."""

    @function_tool
    async def save_languages(
        languages: list[Language], any_language: bool = False
    ) -> None:
        """Save the languages, the one to start in first."""

    ctx = ChatContext()
    ctx.add_message(role="system", content=READ_LANGUAGES_PROMPT)
    ctx.add_message(
        role="user",
        content=json.dumps(
            {"instructions": instructions or "", "first_line": opening or ""},
            ensure_ascii=False,
        ),
    )
    async with (
        asyncio.timeout(CLASSIFY_TIMEOUT_SECONDS),
        llm.chat(
            chat_ctx=ctx,
            tools=[save_languages],
            tool_choice="required",
            conn_options=APIConnectOptions(
                max_retry=0, timeout=CLASSIFIER_REQUEST_TIMEOUT_SECONDS
            ),
        ) as stream,
    ):
        response = await stream.collect()
    known = list(get_args(Language))
    for call in response.tool_calls:
        if call.name == "save_languages":
            args = json.loads(call.arguments)
            codes = list(args.get("languages") or [])
            if args.get("any_language"):
                codes += known
            return [code for code in dict.fromkeys(codes) if code in known] or None
    return None


def _leaves(model: Any, attribute: str) -> list[Any]:
    """The providers behind a FallbackAdapter (``attribute`` holds them in
    livekit-agents 1.8) and Hail's spell-tag wrapper."""
    out: list[Any] = []
    for item in getattr(model, attribute, [model]):
        while isinstance(item, WithoutSpellTags):
            item = item._wrapped
        out.append(item)
    return out


def stt_follows_language(stt: agents_stt.STT | None) -> bool:
    """Whether every recognizer of the call can hear many languages in one
    stream: Deepgram on Nova-3. Speechmatics and older Deepgram models
    hear one language per stream."""
    if stt is None:
        return False
    leaves = _leaves(stt, "_stt_instances")
    return bool(leaves) and all(
        isinstance(s, deepgram_plugin.STT) and s._opts.model.startswith("nova-3")
        for s in leaves
    )


def stt_hear_many(stt: agents_stt.STT) -> None:
    """Switch every recognizer to ``multi``; live streams reconnect with it."""
    for s in _leaves(stt, "_stt_instances"):
        s.update_options(language=MULTI)


def _provider(tts: Any) -> str | None:
    if isinstance(tts, cartesia_plugin.TTS):
        return "cartesia"
    if isinstance(tts, elevenlabs_plugin.TTS):
        return "elevenlabs"
    if isinstance(tts, assemblyai_plugin.TTS):
        return "assemblyai"
    if isinstance(tts, xai_plugin.TTS):
        return "xai"
    if isinstance(tts, google_plugin.beta.GeminiTTS):
        return "gemini"
    return None


def tts_speaks(tts: agents_tts.TTS | None, code: str) -> bool:
    """Whether every voice of the call speaks ``code`` (an unknown voice
    does not count as speaking it)."""
    if tts is None or code not in SUPPORTED_LANGUAGES:
        return False
    speakers = SUPPORTED_LANGUAGES[code].tts
    leaves = _leaves(tts, "_tts_instances")
    return bool(leaves) and all(_provider(t) in speakers for t in leaves)


def set_tts_language(tts: agents_tts.TTS, code: str) -> None:
    """Point every voice at ``code``, in each provider's own form. Gemini
    takes no language: it speaks the language of the text."""
    for t in _leaves(tts, "_tts_instances"):
        provider = _provider(t)
        if provider in ("cartesia", "assemblyai"):
            t.update_options(language=code)
        elif provider == "elevenlabs":
            t.update_options(language=elevenlabs_language(code))
        elif provider == "xai":
            t.update_options(language=xai_language(code))


def usable_languages(
    codes: Sequence[str], configured: str, tts: agents_tts.TTS | None
) -> list[str]:
    """The languages the call can follow the person into, besides the
    configured one: allowed by the setup, known to Hail, spoken by every
    voice of the call."""
    return [c for c in codes if c != configured and tts_speaks(tts, c)]


def transcript_language(language: object) -> str | None:
    """A transcript's language as Hail's base code ("zh-HK" is "zh")."""
    if not language:
        return None
    return str(language).split("-")[0].lower()


class LanguageFollower:
    """Keeps the voice in the language the person last spoke, among the
    languages the call allows."""

    def __init__(self, tts: agents_tts.TTS, allowed: Sequence[str], current: str):
        self._tts = tts
        self._allowed = frozenset(allowed)
        self.current = current

    def heard(self, language: object) -> None:
        code = transcript_language(language)
        if code is None or code == self.current or code not in self._allowed:
            return
        try:
            set_tts_language(self._tts, code)
        except Exception:
            logger.warning("voice language not changed", exc_info=True)
            return
        self.current = code


__all__ = [
    "MULTI",
    "LanguageFollower",
    "read_languages",
    "set_tts_language",
    "stt_follows_language",
    "stt_hear_many",
    "transcript_language",
    "tts_speaks",
    "usable_languages",
]
