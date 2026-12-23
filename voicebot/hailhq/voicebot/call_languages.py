"""Calls whose instructions allow more than one language.

A call has one configured language, and speech recognition starts in it.
When the agent's instructions also tell it to speak other languages ("answer
in Chinese; if the caller speaks English, answer in English"), the call
follows the person into them:

1. The agent's own model never sees this step: a house checker reads the
   instructions and the opening line once, at the start of the call, and
   names the languages they allow (``read_languages``). It runs beside the
   opening and fails open to the one configured language.
2. Deepgram Nova-3 hears every Hail language in one stream with
   ``language=multi`` and tags each transcript with its language. The call
   switches to it only when every recognizer of the call is Nova-3.
   https://developers.deepgram.com/docs/multilingual-code-switching
   https://developers.deepgram.com/docs/models-languages-overview
3. Each transcript in another allowed language gives the agent the voice
   Hail picks for that language (``CallVoices``): the call's own voice where
   it speaks the language, else a voice from Hail's catalogue for it.
4. The agent's language section then names those languages
   (``hailhq.core.prompts.call_language_section``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any, get_args

from hailhq.core.languages import SUPPORTED_LANGUAGES, Language
from hailhq.voicebot.classify import (
    CLASSIFIER_REQUEST_TIMEOUT_SECONDS,
    CLASSIFY_TIMEOUT_SECONDS,
)
from hailhq.voicebot.spell import WithoutSpellTags
from livekit.agents import APIConnectOptions
from livekit.agents import stt as agents_stt
from livekit.agents import tts as agents_tts
from livekit.agents.llm import LLM, ChatContext, function_tool
from livekit.plugins import deepgram as deepgram_plugin

logger = logging.getLogger("hailhq.voicebot")

# Deepgram's one-stream mode for many languages. Nova-3 general hears every
# Hail language in it; Nova-3 Medical only ten (checked 2026-12-22).
MULTI = "multi"
MULTI_MODELS = frozenset({"nova-3", "nova-3-general"})

READ_LANGUAGES_PROMPT = """\
You read the setup of an AI phone agent: its instructions and the first line \
it says. Save every language the agent is told or allowed to speak with the \
person on the line, the one it should start in first. Count a language when \
the instructions name it for speaking, including one the agent may switch \
to when the person prefers it, and count the language the first line is \
written in. Do not count a language mentioned for another reason (a \
product, a place, a person's background), and do not count the language the \
instructions are written in unless they name it for speaking. With no \
language named for speaking and no first line, save an empty list. Set \
any_language to true only when the instructions let the agent answer in \
whatever language the person uses, with no fixed list of languages. When \
there is a first line, also save the language it is written in. Save a \
start language only when the instructions say which language to start in or \
use by default, not for a language used only when the person speaks it."""


async def read_languages(
    llm: LLM, instructions: str | None, opening: str | None
) -> list[str] | None:
    """The languages the agent's setup allows, the starting one first (all of
    Hail's languages when it may answer in any), or None when the checker
    saved none or there is nothing to read. Provider errors and timeouts
    raise: the caller keeps the configured language."""
    if not (instructions or "").strip() and not (opening or "").strip():
        return None

    @function_tool
    async def save_languages(
        languages: list[Language],
        any_language: bool = False,
        first_line_language: Language | None = None,
        start_language: Language | None = None,
    ) -> None:
        """Save the languages, the one to start in first; the language the
        first line is written in (none without a first line); and the
        language the instructions tell the agent to start or default to
        (none when they do not say)."""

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
            named = [c for c in args.get("languages") or [] if c in known]
            codes = named + (known if args.get("any_language") else [])
            first_line = args.get("first_line_language")
            if not (opening or "").strip() or first_line not in known:
                first_line = None
            start = args.get("start_language")
            found = Languages(dict.fromkeys(codes))
            # The opening's language: the first line's when there is one,
            # else the one the instructions say to start in. Never a
            # language allowed only as a reply to the person.
            found.opening = first_line or (start if start in known else None)
            return found or None
    return None


class Languages(list[str]):
    """The languages a setup allows, and the one its opening is in
    (``opening``, None when the setup does not say)."""

    opening: str | None = None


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
    stream: Deepgram on Nova-3 general. Speechmatics and other Deepgram
    models hear one language per stream."""
    if stt is None:
        return False
    leaves = _leaves(stt, "_stt_instances")
    return bool(leaves) and all(
        isinstance(s, deepgram_plugin.STT) and s._opts.model in MULTI_MODELS
        for s in leaves
    )


def stt_hear_many(stt: agents_stt.STT) -> None:
    """Switch every recognizer to ``multi``; live streams reconnect with it.
    No numerals: like every ``multi`` stream Hail opens (``build_stt``)."""
    for s in _leaves(stt, "_stt_instances"):
        s.update_options(language=MULTI, numerals=False)


# The longest wait for a moment when the reconnect loses no words.
QUIET_WAIT_SECONDS = 10.0


class SpeechWatch:
    """Whether the person's last speech still owes its final transcript.
    Attached before the session starts, so it sees every sentence."""

    def __init__(self, session: Any) -> None:
        self._session = session
        self.owed = False
        self._changed = asyncio.Event()
        session.on("user_state_changed", self._on_state)
        session.on("user_input_transcribed", self._on_transcript)
        session.on("agent_state_changed", self._on_any)

    def _on_state(self, ev: Any) -> None:
        if ev.new_state == "speaking":
            self.owed = True
        self._changed.set()

    def _on_transcript(self, ev: Any) -> None:
        # One sentence can get several finals, one at each short pause: an
        # interim with words after a final means a final is owed again.
        if ev.is_final:
            self.owed = False
        elif (getattr(ev, "transcript", "") or "").strip():
            self.owed = True
        self._changed.set()

    def _on_any(self, _ev: Any) -> None:
        self._changed.set()

    def no_words_lost(self) -> bool:
        """Before the session runs there is no stream. Once it runs, a
        reconnect loses nothing while the person is not speaking and their
        last sentence has its final transcript."""
        if getattr(self._session, "agent_state", None) == "initializing":
            return True
        if getattr(self._session, "user_state", None) == "speaking":
            return False
        return not self.owed

    async def changed(self) -> None:
        self._changed.clear()
        await self._changed.wait()

    def close(self) -> None:
        self._session.off("user_state_changed", self._on_state)
        self._session.off("user_input_transcribed", self._on_transcript)
        self._session.off("agent_state_changed", self._on_any)


async def when_quiet(watch: SpeechWatch) -> None:
    """Return when recognition can reconnect without losing words
    (``SpeechWatch.no_words_lost``), at most ``QUIET_WAIT_SECONDS``: a
    reconnect drops the words of a sentence in progress and the final still
    owed for one just ended."""

    async def _quiet() -> None:
        while not watch.no_words_lost():
            await watch.changed()

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(_quiet(), QUIET_WAIT_SECONDS)


def usable_languages(
    codes: Sequence[str],
    configured: str,
    speaks: Callable[[str], bool] = lambda _code: True,
) -> list[str]:
    """The languages the call can follow the person into, besides the
    configured one: allowed by the setup, spoken by Hail, and by a voice
    the call may use (``speaks``)."""
    return [
        c for c in codes if c != configured and c in SUPPORTED_LANGUAGES and speaks(c)
    ]


class CallVoices:
    """The call's voice in each language it speaks, and the language the
    agent's voice speaks now (``current``).

    The configured language keeps the session's voice. Another language gets
    the voice chain ``build`` makes for it, with the call's own settings:
    the call's chosen voice where it speaks that language, else a voice from
    Hail's catalogue for it, with the same backups (``pipeline.build_tts``).
    Each is made on first use, never ahead (a call that allows any language
    would make dozens), and reused. One that cannot be made leaves the voice
    as it is.
    """

    def __init__(
        self,
        configured: str,
        voice: agents_tts.TTS | None,
        build: Callable[[str], agents_tts.TTS],
    ) -> None:
        self.configured = configured
        self.current = configured
        self._voices: dict[str, agents_tts.TTS | None] = {configured: voice}
        self._made: list[agents_tts.TTS] = []
        self._build = build
        self._closed = False
        # The language the opening's text opens in, from the language read
        # (None: the configured one). Only the opening uses it.
        self.opening: str | None = None
        # Set once the opening's language is chosen.
        self.opening_fixed = False
        # False while an opening is still to be said (``OpeningLanguage``):
        # the person's words move the voice only after it, so no part of the
        # opening is made or said in another language's voice.
        self.opening_said = True
        self.follower: LanguageFollower | None = None
        # Set once the language read and the opening's voice are settled
        # (also when there is nothing to read).
        self.read_done = asyncio.Event()

    def for_language(self, code: str) -> agents_tts.TTS | None:
        if self._closed and code not in self._voices:
            # The call is ending: a voice made now would never be closed.
            return None
        if code not in self._voices:
            try:
                voice: agents_tts.TTS | None = self._build(code)
            except Exception:
                logger.warning("no voice for language %s", code, exc_info=True)
                voice = None
            self._voices[code] = voice
            if voice is not None:
                self._made.append(voice)
        return self._voices[code]

    def use(self, agent: Any, code: str) -> bool:
        """Give ``agent`` the voice for ``code`` (True), or keep its voice
        when none speaks it or the change fails (False)."""
        if code == self.current:
            return True
        voice = self.for_language(code)
        if voice is None:
            return False
        try:
            # LiveKit reads the agent's voice at each reply.
            agent.update_options(tts=voice)
        except Exception:
            logger.warning("voice not changed to %s", code, exc_info=True)
            return False
        self.current = code
        return True

    async def aclose(self) -> None:
        """Close the voices made here; the session closes its own. No voice
        is made after this."""
        self._closed = True
        for voice in self._made:
            with contextlib.suppress(Exception):
                await voice.aclose()
        self._made.clear()


# The longest the opening waits for the language read (one house-model
# request, already running since before the session started). Outbound calls
# read it while the phone rings; a later read leaves the opening as it is.
OPENING_LANGUAGE_WAIT_SECONDS = 2.0


class OpeningLanguage:
    """The language the opening is spoken in: the one the greeting or the
    instructions open in, when the language read names it in time (see
    ``follow_call_languages``), else the configured one. Chosen once, on
    the first call. Each call also gives the agent that language's voice:
    the person's own words may have moved it since. The read never moves
    the voice itself, so a phone menu is worked in the configured voice."""

    def __init__(self, voices: CallVoices, agent: Any) -> None:
        self._voices = voices
        self._agent = agent
        self._chosen: str | None = None
        voices.opening_said = False

    def said(self) -> None:
        """The opening was said (or given up): the voice follows the person
        from now on, starting with what they said during it."""
        self._voices.opening_said = True
        if self._voices.follower is not None:
            self._voices.follower.catch_up()

    async def __call__(self) -> str:
        if self._chosen is None and not self._voices.opening_fixed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._voices.read_done.wait(), OPENING_LANGUAGE_WAIT_SECONDS
                )
        return self.now()

    async def ahead(self) -> str | None:
        """For audio made before the opening is said (during answering
        machine detection, when a phone menu may still answer): the
        configured language when the opening will be in it and the voice
        speaks it, else None (make nothing ahead). Never fixes the choice
        nor moves the voice: a menu is worked in the configured voice, and
        a greeting after it picks its language when it is said."""
        if self._chosen is None and not self._voices.opening_fixed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._voices.read_done.wait(), OPENING_LANGUAGE_WAIT_SECONDS
                )
        configured = self._voices.configured
        wanted = self._chosen or self._voices.opening or configured
        if wanted != configured or self._voices.current != configured:
            return None
        return configured

    def now(self) -> str:
        """Fix the opening's language without waiting: the one its text
        opens in, never the one the person spoke last."""
        if self._chosen is None:
            self._voices.opening_fixed = True
            wanted = self._voices.opening or self._voices.configured
            if not self._voices.use(self._agent, wanted):
                wanted = self._voices.configured
            self._chosen = wanted
        if not self._voices.opening_said and not self._voices.use(
            self._agent, self._chosen
        ):
            logger.warning("opening voice for %s not set", self._chosen)
        return self._chosen

    def fitted(
        self, fitted: Callable[[], str | None] | None
    ) -> Callable[[], str | None] | None:
        """The greeting fitted to the AI notice is in the configured
        language: unused when the opening is in another."""
        return fitted if self.now() == self._voices.configured else None


def transcript_language(language: object) -> str | None:
    """A transcript's language as Hail's base code ("zh-HK" is "zh")."""
    if not language:
        return None
    return str(language).split("-")[0].lower()


# A one-word final ("OK", a name, a noise) gets a language tag too, often
# the wrong one: the voice moves only on a final of at least this many words.
MIN_SWITCH_WORDS = 2

# Scripts written without spaces between words: each character counts as a
# word (Unicode character name prefixes).
_UNSPACED_SCRIPTS = ("CJK", "HIRAGANA", "KATAKANA", "THAI", "LAO", "KHMER", "MYANMAR")


def word_count(text: str) -> int:
    """Words in a transcript, in any script: space-separated words, and each
    character of a script written without spaces."""
    count = 0
    for token in text.split():
        unspaced = sum(
            1 for ch in token if unicodedata.name(ch, "").startswith(_UNSPACED_SCRIPTS)
        )
        count += unspaced or 1
    return count


class LanguageFollower:
    """Gives the agent the voice of the language the person last spoke,
    among the languages the call allows."""

    def __init__(
        self,
        agent: Any,
        voices: CallVoices,
        allowed: Sequence[str],
    ) -> None:
        self._agent = agent
        self._voices = voices
        self._allowed = frozenset(allowed)
        # The last language heard while the opening was still to be said.
        self._held: object = None
        voices.follower = self

    @property
    def current(self) -> str:
        return self._voices.current

    def heard(self, language: object, transcript: str = "") -> None:
        """A final transcript: follow its language when it is long enough
        to tell."""
        if word_count(transcript) < MIN_SWITCH_WORDS:
            return
        if not self._voices.opening_said:
            self._held = language
            return
        self.switch(language)

    def catch_up(self) -> None:
        """Follow the language heard while the opening was said."""
        held, self._held = self._held, None
        if held is not None:
            self.switch(held)

    def switch(self, language: object) -> None:
        """Give the agent the voice for ``language`` when the call allows it
        and a voice speaks it; else keep the voice."""
        code = transcript_language(language)
        if code is None or code == self.current or code not in self._allowed:
            return
        self._voices.use(self._agent, code)


__all__ = [
    "MIN_SWITCH_WORDS",
    "MULTI",
    "MULTI_MODELS",
    "OPENING_LANGUAGE_WAIT_SECONDS",
    "QUIET_WAIT_SECONDS",
    "CallVoices",
    "LanguageFollower",
    "Languages",
    "OpeningLanguage",
    "SpeechWatch",
    "read_languages",
    "stt_follows_language",
    "stt_hear_many",
    "transcript_language",
    "usable_languages",
    "when_quiet",
    "word_count",
]
