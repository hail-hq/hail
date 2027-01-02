"""Calls that follow the caller into other languages.

A language the person asks for is another matter: every call moves into it
(``hailhq.voicebot.language_switch``).

A call has one configured language, and speech recognition starts in it.
Only with ``follow_caller_language`` on (the call's own value, else its
agent's setting, else the workspace's; off by default) does the call follow
the person into any language its voices can speak:

1. Deepgram Nova-3 hears every Hail language in one stream with
   ``language=multi``. The call follows only when every recognizer of the
   call is Nova-3; it switches before the session starts, so no words are
   lost to a reconnect.
   https://developers.deepgram.com/docs/multilingual-code-switching
   https://developers.deepgram.com/docs/models-languages-overview
2. The greeting's language is told locally from its text
   (``greeting_language``): a greeting in another language opens the call
   in a voice for it.
3. Speech recognition reports the language of each thing the person says
   (``CallVoices.hear``). While it is the language the voice speaks now,
   or unknown, each reply goes to the voice at once, as on a call in one
   language. Once the person speaks another language the call can speak,
   its voice is made off the event loop, and the next reply is read before
   it is spoken: it gets a voice for the language its own text is in
   (``reply_language``). What the person said never picks the voice alone:
   an English reply gets an English voice, whatever the person spoke. A
   reply in another language while the person still speaks the voice's
   language (they ask for another one in it) keeps the voice it has.
4. The agent's language section names those languages
   (``hailhq.core.prompts.call_language_section``).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, get_args

from hailhq.core.languages import SUPPORTED_LANGUAGES, Language
from hailhq.voicebot.spell import WithoutSpellTags
from livekit.agents import stt as agents_stt
from livekit.agents import tokenize
from livekit.agents import tts as agents_tts
from livekit.agents.language import LanguageCode
from livekit.plugins import deepgram as deepgram_plugin
from py3langid.langid import MODEL_FILE, LanguageIdentifier

logger = logging.getLogger("hailhq.voicebot")

# Deepgram's one-stream mode for many languages. Nova-3 general hears every
# Hail language in it; Nova-3 Medical only ten (checked 2026-12-22).
MULTI = "multi"
MULTI_MODELS = frozenset({"nova-3", "nova-3-general"})
# The longest a reply or the opening waits for the voice of a language that
# is still being made (``CallVoices.ready``). Made off the loop as soon as
# the person speaks the language, it is ready long before.
VOICE_READY_SECONDS = 2.0


def provider_leaves(model: Any, attribute: str) -> list[Any]:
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
    leaves = provider_leaves(stt, "_stt_instances")
    return bool(leaves) and all(
        isinstance(s, deepgram_plugin.STT) and s._opts.model in MULTI_MODELS
        for s in leaves
    )


def stt_hear_many(stt: agents_stt.STT) -> None:
    """Switch every recognizer to ``multi``. Called before the session
    opens a stream, so no words are lost to a reconnect. Numerals on:
    Deepgram writes spoken numbers as digits in the languages it can, also
    in ``multi``, and leaves them as words in the others, so an order
    number or a product code comes through as written.
    https://developers.deepgram.com/docs/numerals"""
    for s in provider_leaves(stt, "_stt_instances"):
        if str(s._opts.language) != MULTI:
            s.update_options(language=MULTI, numerals=True)


def usable_languages(
    codes: Sequence[str],
    configured: str,
    speaks: Callable[[str], bool] = lambda _code: True,
) -> list[str]:
    """The languages the call can follow the person into, besides the
    configured one: among ``codes``, spoken by Hail, and by a voice the
    call may use (``speaks``)."""
    return [
        c for c in codes if c != configured and c in SUPPORTED_LANGUAGES and speaks(c)
    ]


class CallVoices:
    """The call's voice in each language it speaks, the languages it may
    speak (``allowed``), and the language the agent's voice speaks now
    (``current``).

    The configured language keeps the session's voice. Another language gets
    the voice chain ``build`` makes for it, with the call's own settings:
    the call's chosen voice where it speaks that language, else a voice from
    Hail's catalogue for it, with the same backups (``pipeline.build_tts``).
    Each is made when the person speaks its language (``hear``) or the
    opening is in it (``prepare``), never for every language (a call that
    allows any language would make dozens), off the event loop, and reused.
    One that cannot be made leaves the voice as it is.
    """

    def __init__(
        self,
        configured: str,
        voice: agents_tts.TTS | None,
        build: Callable[[str], agents_tts.TTS],
    ) -> None:
        self.configured = configured
        self.current = configured
        # The configured language first, then the others the call follows
        # the person into (``follow``). One language: every reply keeps the
        # call's voice.
        self.allowed: tuple[str, ...] = (configured,)
        self._voices: dict[str, agents_tts.TTS | None] = {configured: voice}
        self._made: list[agents_tts.TTS] = []
        self._build = build
        self._closed = False
        # The language the opening's text opens in, the greeting's
        # (None: the configured one). Only the opening uses it.
        self.opening: str | None = None
        # Languages the person asked for (``asked_for``): their voice may be
        # made although the call does not speak them yet.
        self._asked: set[str] = set()
        # Set once the opening's language is chosen (``OpeningLanguage``).
        self.opening_fixed = False
        # Languages whose voice could not be made or set: never allowed
        # again on this call (``_drop``).
        self.dropped: set[str] = set()
        # Names the languages left in the agent's instructions after a drop
        # (set by the call once its instructions name the languages).
        self.on_drop: Callable[[Sequence[str]], Awaitable[object]] | None = None
        self._pending: set[asyncio.Task[object]] = set()
        # Voices being made off the loop (``prepare``).
        self._making: dict[str, asyncio.Task[agents_tts.TTS | None]] = {}
        # The language speech recognition heard in the person's last words
        # (``hear``), None when unknown.
        self.heard: str | None = None

    def follow(self, also: Sequence[str], opening: str | None = None) -> None:
        """The call speaks ``also`` besides its configured language, and its
        opening is in ``opening`` (None: the configured one; too late once
        the opening's language is chosen). ``follow(())`` returns the call
        to its one language. A language dropped before stays out."""
        self.allowed = (
            self.configured,
            *(c for c in also if c not in self.dropped and c != self.configured),
        )
        if not self.opening_fixed:
            self.opening = opening if opening in self.allowed else None

    def _drop(self, code: str) -> None:
        """No voice speaks ``code`` on this call: replies are never given it,
        and the agent's instructions stop naming it (``on_drop``), so later
        replies are written in a language the voice speaks."""
        if code == self.configured or code in self.dropped:
            return
        self.dropped.add(code)
        if code not in self.allowed:
            return
        logger.warning("language %s left out: its voice could not be set", code)
        self.allowed = tuple(c for c in self.allowed if c != code)
        if self.opening == code and not self.opening_fixed:
            self.opening = None
        if self.on_drop is None:
            return
        try:
            task = asyncio.get_running_loop().create_task(
                self.on_drop(self.allowed[1:])  # type: ignore[arg-type]
            )
        except Exception:
            logger.warning("instructions not changed after %s", code, exc_info=True)
            return
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def hear(self, language: str | None) -> None:
        """Speech recognition heard the person in ``language`` (a BCP-47
        code, ``multi`` or None when it did not say). A language the call
        speaks that the voice does not gets its voice made now, so it is
        ready for the reply."""
        self.heard = heard_language(language)
        if self.switching():
            self.prepare(self.heard)  # type: ignore[arg-type]

    def switching(self) -> bool:
        """Whether the person last spoke another language the call speaks
        than the voice's: only then is a reply read before it is spoken."""
        return (
            self.heard is not None
            and self.heard != self.current
            and self.heard in self.allowed
        )

    def prepare(self, code: str) -> None:
        """Start making the voice for ``code`` off the event loop, unless it
        is made, being made, or the call does not speak ``code``."""
        if (
            self._closed
            or code in self._voices
            or code in self._making
            or (code not in self.allowed and code not in self._asked)
        ):
            return
        try:
            task = asyncio.get_running_loop().create_task(self._make(code))
        except RuntimeError:
            return
        self._making[code] = task

    async def _make(self, code: str) -> agents_tts.TTS | None:
        # A voice is made from settings, keys and credential files: in a
        # thread, so no other call on this worker waits for it.
        work = asyncio.ensure_future(asyncio.to_thread(self._build, code))
        try:
            voice: agents_tts.TTS | None = await asyncio.shield(work)
        except asyncio.CancelledError:
            # The call ended (``aclose``) while the thread still makes the
            # voice: close it once it is made, so it is never left open.
            work.add_done_callback(_close_when_made)
            raise
        except Exception:
            logger.warning("no voice for language %s", code, exc_info=True)
            voice = None
        if voice is not None and self._closed:
            # The call ended while it was made: it would never be closed.
            with contextlib.suppress(Exception):
                await voice.aclose()
            return None
        self._voices[code] = voice
        self._making.pop(code, None)
        if voice is not None:
            self._made.append(voice)
            with contextlib.suppress(Exception):
                # Opens its connection now, not on the reply's first words.
                voice.prewarm()
        return voice

    async def ready(
        self, code: str, timeout: float = VOICE_READY_SECONDS
    ) -> agents_tts.TTS | None:
        """The voice for ``code``, made off the loop if needed, waiting at
        most ``timeout``. None when none speaks it or it is not made yet."""
        if code in self._voices:
            return self._voices[code]
        self.prepare(code)
        task = self._making.get(code)
        if task is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            # The call ended while the voice was made (``aclose``): the
            # waiting reply keeps its voice.
            return None
        except Exception:
            logger.warning("voice for %s not ready in time", code)
            return None

    async def take(self, agent: Any, code: str) -> bool:
        """Give ``agent`` the voice for ``code`` once it is made (``ready``,
        bounded), as ``use``."""
        if code != self.current:
            await self.ready(code)
        return self.use(agent, code)

    async def asked_for(
        self, code: str, timeout: float = VOICE_READY_SECONDS
    ) -> agents_tts.TTS | None:
        """The voice for a language the person asked for, also one the call
        did not speak so far. It changes nothing yet: ``move`` does."""
        self._asked.add(code)
        return await self.ready(code, timeout)

    def move(self, agent: Any, code: str, *, only: bool) -> bool:
        """Speak ``code``, asked for on the call, from now on. Its voice is
        made (``asked_for``). ``only``: the call hears nothing else from now
        on, so no reply gets another voice. False keeps everything as it
        was."""
        if not self.use(agent, code):
            return False
        if only:
            self.allowed = (code,)
        return True

    def for_language(self, code: str) -> agents_tts.TTS | None:
        """The voice made for ``code``; None when none is made yet or none
        speaks it. Never makes one: ``ready`` does, off the loop."""
        return self._voices.get(code)

    def use(self, agent: Any, code: str) -> bool:
        """Give ``agent`` the voice for ``code`` (True), or keep its voice
        when none speaks it or the change fails (False)."""
        if code == self.current:
            return True
        if code not in self._voices:
            # Not made yet: keep the voice; the language stays allowed.
            self.prepare(code)
            return False
        voice = self._voices[code]
        if voice is None:
            self._drop(code)
            return False
        try:
            # LiveKit reads the agent's voice when each synthesis starts.
            agent.update_options(tts=voice)
        except Exception:
            logger.warning("voice not changed to %s", code, exc_info=True)
            self._drop(code)
            return False
        self.current = code
        return True

    async def aclose(self) -> None:
        """Close the voices made here; the session closes its own. No voice
        is made after this."""
        self._closed = True
        for task in list(self._pending):
            task.cancel()
        for making in list(self._making.values()):
            making.cancel()
        for voice in self._made:
            with contextlib.suppress(Exception):
                await voice.aclose()
        self._made.clear()


# Closing voices made after their call ended (``_close_when_made``): kept
# here so the event loop does not drop them before they finish.
_LATE_CLOSES: set[asyncio.Task[None]] = set()


async def _close_quietly(voice: agents_tts.TTS) -> None:
    with contextlib.suppress(Exception):
        await voice.aclose()


def _close_when_made(work: asyncio.Future[agents_tts.TTS | None]) -> None:
    """Close the voice a thread finished making after its call ended."""
    if work.cancelled() or work.exception() is not None:
        return
    voice = work.result()
    if voice is None:
        return
    try:
        task = asyncio.get_running_loop().create_task(_close_quietly(voice))
    except RuntimeError:
        return
    _LATE_CLOSES.add(task)
    task.add_done_callback(_LATE_CLOSES.discard)


class OpeningLanguage:
    """The language the opening's lines are built in (the AI notice, the
    greeting fitted to it): the one the greeting is written in, when the
    call follows it, else the configured one."""

    def __init__(self, voices: CallVoices, agent: Any) -> None:
        self._voices = voices
        self._agent = agent
        self._chosen: str | None = None

    def _wanted(self) -> str:
        configured = self._voices.configured
        wanted = self._voices.opening or configured
        if wanted != configured and self._voices.for_language(wanted) is None:
            return configured
        return wanted

    async def ready(self) -> None:
        """Wait (bounded) for the opening language's voice, made off the
        loop since the call started (``CallVoices.prepare``)."""
        wanted = self._voices.opening
        if wanted is not None and wanted != self._voices.configured:
            await self._voices.ready(wanted)

    async def ahead(self) -> str:
        """For lines made before the opening is said (during answering
        machine detection, when a phone menu may still answer): the
        language now, without fixing it, and its voice, so a line too
        short for its text to tell is made in it. A phone menu hears no
        reply (``tts_node``). A line made in another language than the one
        said is made again when it is said."""
        await self.ready()
        if self._chosen is not None:
            return self._kept()
        spoken = self._wanted()
        self._voices.use(self._agent, spoken)
        return spoken

    def _kept(self) -> str:
        # A call back to its one language (``follow(())``): the rest of the
        # opening is built in the configured language, so its text always
        # matches the voice that says it.
        if self._chosen in self._voices.allowed:
            return self._chosen
        return self._voices.configured

    def now(self) -> str:
        """Fix the opening's language once, and give the agent its voice:
        a short line can be too short for its text to tell
        (``reply_language``). Await ``ready`` first."""
        if self._chosen is None:
            self._voices.opening_fixed = True
            self._chosen = self._wanted()
        # A call back to its one language keeps the call's voice: with one
        # language, no reply picks it again (``_kept``).
        if self._chosen not in self._voices.allowed:
            return self._kept()
        if not self._voices.use(self._agent, self._chosen):
            # The voice did not change: the opening is built in the
            # configured language, so its text matches the voice that says it.
            logger.warning("opening voice for %s not set", self._chosen)
            self._chosen = self._voices.configured
            self._voices.use(self._agent, self._chosen)
        return self._chosen

    def spoken(self) -> str:
        """For a line said into the call at any time (the AI line a
        voicemail message starts with): the opening's language while the
        opening is not said yet, then the language the call speaks now, with
        the voice it already has. A call that changed language after its
        opening keeps that language and voice: ``now`` would set the
        opening's voice again. Await ``ready`` first."""
        if self._chosen is None:
            return self.now()
        return self._voices.current

    def fitted(
        self, fitted: Callable[[], str | None] | None
    ) -> Callable[[], str | None] | None:
        """The greeting fitted to the AI notice is in the configured
        language: unused when the opening is in another."""
        return fitted if self.now() == self._voices.configured else None


# A reply's language is told from its first sentences of at least this many
# words (``word_count``, names left out), or the whole reply when it is
# shorter.
TEXT_LANGUAGE_WORDS = 8
# The fewest words, names left out, that move the voice.
TEXT_LANGUAGE_MIN_WORDS = 3
# The most words a reply waits for before its voice is picked, when its
# first sentence runs long.
TEXT_LANGUAGE_MAX_WORDS = 20
# The share of the likelihood the most likely of the call's languages needs
# before the voice changes (py3langid's probabilities, kept to the call's
# languages). Below it, as for "OK." or a name, the voice stays.
TEXT_LANGUAGE_CONFIDENCE = 0.9


@functools.cache
def _identifier() -> LanguageIdentifier:
    # py3langid (BSD-3-Clause): a small n-gram model with every Hail language.
    # https://github.com/adbar/py3langid
    return LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)


def warm_text_languages() -> None:
    """Load the text language model before a call takes the process (it
    takes a fraction of a second, too long inside a call)."""
    _identifier()


_SENTENCES = tokenize.blingfire.SentenceTokenizer(min_sentence_len=1)


def enough_to_tell(text: str) -> bool:
    """Whether the start of a reply is enough to tell its language: a
    finished sentence with at least ``TEXT_LANGUAGE_WORDS`` words up to it,
    names left out as ``text_language`` leaves them out, or
    ``TEXT_LANGUAGE_MAX_WORDS`` words."""
    if word_count(text) >= TEXT_LANGUAGE_MAX_WORDS:
        return True
    # A sentence is finished once the next one starts.
    return (
        word_count(without_names(text)) >= TEXT_LANGUAGE_WORDS
        and len(_SENTENCES.tokenize(text)) > 1
    )


def _ends_sentence(token: str) -> bool:
    """Whether ``token`` ends with a full stop, question or exclamation
    mark of any script."""
    mark = token.rstrip("\"'\u2019\u201d\u00bb)")[-1:]
    return bool(mark) and any(
        part in unicodedata.name(mark, "")
        for part in ("FULL STOP", "QUESTION MARK", "EXCLAMATION MARK")
    )


def without_names(text: str) -> str:
    """``text`` without the words written with a capital letter inside a
    sentence: names of people, streets and places, which say little about
    the language around them ("Perfect, Sam Lee at Northgate Avenue 12,
    right?" is English, whatever language the names come from). Scripts
    without capital letters keep every word."""
    kept: list[str] = []
    starts = True
    for token in text.split():
        first = next((ch for ch in token if ch.isalpha()), "")
        if starts or not first.isupper():
            kept.append(token)
        if first:
            starts = False
        if _ends_sentence(token):
            starts = True
    return " ".join(kept)


def _likeliest(text: str, candidates: Sequence[str], current: str | None) -> str | None:
    scores = dict(_identifier().rank(text))
    likely = {code: scores.get(code, 0.0) for code in candidates}
    total = sum(likely.values())
    if total <= 0:
        return None
    best, runner_up = sorted(likely, key=likely.__getitem__, reverse=True)[:2]
    if likely[best] / total >= TEXT_LANGUAGE_CONFIDENCE:
        return best
    # Among many languages, close ones (Danish and Norwegian, Malay and
    # Indonesian, Spanish and Portuguese) share the likelihood, so none gets
    # the share alone. Where those two hold the share together, the closest
    # of them still takes the voice from one that clearly does not speak
    # the text. A share spread wider is a text in no clear language: the
    # voice stays.
    if (
        current in likely
        and best != current
        and (likely[best] + likely[runner_up]) / total >= TEXT_LANGUAGE_CONFIDENCE
        and likely[best] / (likely[best] + likely[current]) >= TEXT_LANGUAGE_CONFIDENCE
    ):
        return best
    return None


def text_language(
    text: str, allowed: Sequence[str], current: str | None = None
) -> str | None:
    """The language ``text`` is written in, among ``allowed``; None when
    there is no choice, or the text is too short or unclear to tell.
    ``current`` is the language the voice speaks now.

    The text is told twice, as written and without its names
    (``without_names``), and both must agree: names alone make an English
    line about a street abroad look foreign, and leaving out every capital
    also leaves out German nouns, so neither reading decides alone. Fewer
    than ``TEXT_LANGUAGE_MIN_WORDS`` words without the names never move the
    voice."""
    candidates = list(dict.fromkeys(allowed))
    plain = without_names(text)
    if len(candidates) < 2 or word_count(plain) < TEXT_LANGUAGE_MIN_WORDS:
        return None
    told = _likeliest(plain, candidates, current)
    if told is None or _likeliest(text, candidates, current) != told:
        return None
    return told


def reply_language(
    text: str,
    allowed: Sequence[str],
    current: str,
    heard: str | None,
    *,
    whole: bool = False,
) -> tuple[bool, str | None]:
    """Whether the start of a reply (``text``; the whole reply when
    ``whole``) is enough to pick its voice, and the language picked among
    ``allowed`` (None: keep the voice). A sure read (``text_language``)
    naming the voice's language (``current``) or the one the person spoke
    (``heard``) decides at once. Any other language waits for a start long
    enough to tell it (``enough_to_tell``), so a few words never move the
    voice alone. A start still not sure then among every language (close
    languages share the likelihood) takes the language the person spoke,
    when the call speaks it and the text reads as it rather than as the
    voice's language: the agent nearly always answers in the person's
    language, and an answer in the voice's own language keeps its voice."""
    told = text_language(text, allowed, current)
    if told is not None and told in (current, heard):
        return True, told
    if whole or enough_to_tell(text):
        if (
            told is None
            and heard is not None
            and heard in allowed
            and text_language(text, (current, heard), current) == heard
        ):
            return True, heard
        return True, told
    return False, None


def heard_language(language: str | None) -> str | None:
    """The Hail language code speech recognition reported (Deepgram's
    ``languages``, sorted by words: ``es-419`` is ``es``); None for
    ``multi``, a missing one or one Hail does not speak."""
    if not language:
        return None
    try:
        code = LanguageCode(str(language)).language
    except Exception:
        return None
    return code if code in SUPPORTED_LANGUAGES else None


def greeting_language(greeting: str | None, configured: str) -> str | None:
    """The language the call's greeting is written in, told locally from
    its text (``text_language`` over every language Hail speaks), so a
    greeting written for each call opens in its own language. None when it
    is the configured language, or too short or unclear to tell."""
    if not (greeting or "").strip():
        return None
    others = [c for c in get_args(Language) if c != configured]
    try:
        told = text_language(greeting or "", [configured, *others], configured)
    except Exception as exc:
        logger.warning("greeting language not told (%s)", type(exc).__name__)
        return None
    return told if told != configured else None


# Scripts written without spaces between words: each character counts as a
# word (Unicode character name prefixes).
_UNSPACED_SCRIPTS = ("CJK", "HIRAGANA", "KATAKANA", "THAI", "LAO", "KHMER", "MYANMAR")


def word_count(text: str) -> int:
    """Words in a text, in any script: space-separated words, and each
    character of a script written without spaces."""
    count = 0
    for token in text.split():
        unspaced = sum(
            1 for ch in token if unicodedata.name(ch, "").startswith(_UNSPACED_SCRIPTS)
        )
        count += unspaced or 1
    return count


__all__ = [
    "MULTI",
    "MULTI_MODELS",
    "TEXT_LANGUAGE_CONFIDENCE",
    "TEXT_LANGUAGE_MAX_WORDS",
    "TEXT_LANGUAGE_MIN_WORDS",
    "TEXT_LANGUAGE_WORDS",
    "VOICE_READY_SECONDS",
    "CallVoices",
    "OpeningLanguage",
    "enough_to_tell",
    "greeting_language",
    "heard_language",
    "reply_language",
    "stt_follows_language",
    "stt_hear_many",
    "text_language",
    "usable_languages",
    "warm_text_languages",
    "without_names",
    "word_count",
]
