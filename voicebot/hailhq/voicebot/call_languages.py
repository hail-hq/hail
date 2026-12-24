"""Calls whose instructions allow more than one language.

A call has one configured language, and speech recognition starts in it.
When the agent's instructions also tell it to speak other languages ("answer
in Chinese; if the caller speaks English, answer in English"), the call
follows the person into them:

1. The agent's own model never sees this step: a house checker reads the
   instructions and names the languages they allow (``read_languages``).
   The answer is kept by a hash of the instructions (``call_language_reads``,
   see ``stored_read``): a call with instructions read before has it at
   once. Nothing waits for it: a call with new instructions opens in its
   configured language, and the read applies when it arrives. It fails
   open to the one configured language. The greeting's language is told
   locally from its text (``greeting_language``), so a greeting written for
   each call needs no read and opens in a voice for its language at once.
2. Deepgram Nova-3 hears every Hail language in one stream with
   ``language=multi``. The call switches to it only when every recognizer
   of the call is Nova-3.
   https://developers.deepgram.com/docs/multilingual-code-switching
   https://developers.deepgram.com/docs/models-languages-overview
3. Each reply is spoken by a voice for the language of its own text
   (``CallVoices.follow_text``, among the languages the call allows): the
   call's own voice where it speaks the language, else a voice from Hail's
   catalogue for it. What the person said never picks the voice: an
   English reply gets an English voice, whatever the person spoke.
4. The agent's language section then names those languages
   (``hailhq.core.prompts.call_language_section``).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any, get_args
from uuid import UUID

from hailhq.core.db import session_scope
from hailhq.core.languages import SUPPORTED_LANGUAGES, Language
from hailhq.core.models import CallLanguageRead
from hailhq.voicebot.spell import WithoutSpellTags
from livekit.agents import APIConnectOptions, tokenize
from livekit.agents import stt as agents_stt
from livekit.agents import tts as agents_tts
from livekit.agents.llm import LLM, ChatContext, function_tool
from livekit.plugins import deepgram as deepgram_plugin
from py3langid.langid import MODEL_FILE, LanguageIdentifier
from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

logger = logging.getLogger("hailhq.voicebot")

# Deepgram's one-stream mode for many languages. Nova-3 general hears every
# Hail language in it; Nova-3 Medical only ten (checked 2026-12-22).
MULTI = "multi"
MULTI_MODELS = frozenset({"nova-3", "nova-3-general"})

READ_LANGUAGES_PROMPT = """\
You read the instructions of an AI phone agent. Save every language the \
agent is told or allowed to speak with the person on the line, the one it \
should start in first. Count a language when the instructions name it for \
speaking, including one the agent may switch to when the person prefers it. \
Do not count a language mentioned for another reason (a product, a place, a \
person's background), and do not count the language the instructions are \
written in unless they name it for speaking. With no language named for \
speaking, save an empty list. Set any_language to true only when the \
instructions let the agent answer in whatever language the person uses, or \
in a language each call gives (such as the language a lead prefers), with \
no fixed list of languages. Save a start language only when the \
instructions say which language to start in or use by default, not for a \
language used only when the person speaks it."""


# The read runs beside the call and no line waits for it, so it gets more
# time than the checks a call waits on (``classify``): a long setup still
# gets its answer, stored for every later call.
READ_LANGUAGES_TIMEOUT_SECONDS = 30.0


async def read_languages(llm: LLM, instructions: str | None) -> list[str] | None:
    """The languages the agent's instructions allow, the starting one first
    (all of Hail's languages when it may answer in any): an empty list when
    the checker saved no language, None when it saved nothing or there is
    nothing to read (never stored, see ``store_read``). The greeting is not
    read here: it can change with every call, and its language is told
    locally (``greeting_language``). Provider errors and timeouts raise: the
    caller keeps the configured language."""
    if not (instructions or "").strip():
        return None

    @function_tool
    async def save_languages(
        languages: list[Language],
        any_language: bool = False,
        start_language: Language | None = None,
    ) -> None:
        """Save the languages, the one to start in first, and the language
        the instructions tell the agent to start or default to (none when
        they do not say)."""

    ctx = ChatContext()
    ctx.add_message(role="system", content=READ_LANGUAGES_PROMPT)
    ctx.add_message(
        role="user",
        content=json.dumps({"instructions": instructions}, ensure_ascii=False),
    )
    async with (
        asyncio.timeout(READ_LANGUAGES_TIMEOUT_SECONDS),
        llm.chat(
            chat_ctx=ctx,
            tools=[save_languages],
            tool_choice="required",
            conn_options=APIConnectOptions(
                max_retry=0, timeout=READ_LANGUAGES_TIMEOUT_SECONDS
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
            start = args.get("start_language")
            found = Languages(dict.fromkeys(codes))
            # The language the instructions open in. Never one allowed only
            # as a reply to the person.
            found.opening = start if start in known else None
            return found
    return None


class Languages(list[str]):
    """The languages a setup allows, and the one its opening is in
    (``opening``, None when the setup does not say). ``fresh`` is False for
    a stored read past ``STORED_READ_MAX_AGE``."""

    opening: str | None = None
    fresh: bool = True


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
    No numerals: like every ``multi`` stream Hail opens (``build_stt``).
    A recognizer already on ``multi`` is left alone: a reconnect drops words."""
    for s in _leaves(stt, "_stt_instances"):
        if str(s._opts.language) != MULTI:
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
    """The call's voice in each language it speaks, the languages it may
    speak (``allowed``), and the language the agent's voice speaks now
    (``current``).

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
        # The configured language first, then the others the setup allows
        # (``follow``). One language: every reply keeps the call's voice.
        self.allowed: tuple[str, ...] = (configured,)
        self._voices: dict[str, agents_tts.TTS | None] = {configured: voice}
        self._made: list[agents_tts.TTS] = []
        self._build = build
        self._closed = False
        # The language the opening's text opens in, from the language read
        # (None: the configured one). Only the opening uses it.
        self.opening: str | None = None
        # Set once the opening's language is chosen (``OpeningLanguage``).
        self.opening_fixed = False
        # Languages whose voice could not be made or set: never allowed
        # again on this call (``_drop``).
        self.dropped: set[str] = set()
        # Names the languages left in the agent's instructions after a drop
        # (set by the agent once its instructions name the languages).
        self.on_drop: Callable[[Sequence[str]], Awaitable[object]] | None = None
        self._pending: set[asyncio.Task[object]] = set()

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

    def follow_text(self, agent: Any, text: str) -> None:
        """Give ``agent`` the voice for the language ``text`` is written in,
        among the languages the call allows. Text too short or unclear to
        tell keeps the voice."""
        code = text_language(text, self.allowed, self.current)
        if code is not None:
            self.use(agent, code)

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
        for voice in self._made:
            with contextlib.suppress(Exception):
                await voice.aclose()
        self._made.clear()


class OpeningLanguage:
    """The language the opening's lines are built in (the AI notice, the
    greeting fitted to it): the one the greeting or the instructions open
    in, when the call already knows it (a stored read, ``stored_read``),
    else the configured one. Never waits for the read: one that arrives
    after the opening's language is chosen changes only later replies."""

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

    def ahead(self) -> str:
        """For lines made before the opening is said (during answering
        machine detection, when a phone menu may still answer): the
        language now, without fixing it. A line made in another language
        than the one said is made again when it is said."""
        if self._chosen is None:
            return self._wanted()
        return self._kept()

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
        (``CallVoices.follow_text``)."""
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


def setup_key(instructions: str | None) -> str:
    """The hash a read is stored by (``call_language_reads``): everything
    the read takes, so a changed setup, prompt or language list reads
    again. ``instructions`` without the call's details: calls of one agent
    with each lead's details, and each lead's own greeting, share it."""
    payload = json.dumps(
        [READ_LANGUAGES_PROMPT, list(get_args(Language)), instructions or ""],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def greeting_language(greeting: str | None, configured: str) -> str | None:
    """The language the call's greeting is written in, told locally from
    its text (``text_language`` over every language Hail speaks), so a
    greeting written per call needs no read. None when it is the configured
    language, or too short or unclear to tell."""
    if not (greeting or "").strip():
        return None
    others = [c for c in get_args(Language) if c != configured]
    try:
        told = text_language(greeting or "", [configured, *others], configured)
    except Exception as exc:
        logger.warning("greeting language not told (%s)", type(exc).__name__)
        return None
    return told if told != configured else None


# A stored read older than this is read again (and stored again) after the
# call it opens: a read the house model got wrong, or one made by an older
# model, lasts about this long.
STORED_READ_MAX_AGE = timedelta(days=7)
# A row unused this long is deleted, a few at each new read stored: a setup
# used once (one prompt per lead) never stays. A setup still in use is read
# again every ``STORED_READ_MAX_AGE``, so it never gets this old.
STORED_READ_KEEP = timedelta(days=30)
EXPIRED_READS_PER_STORE = 100


async def stored_read(organization_id: UUID, key: str) -> Languages | None:
    """The stored read of a setup (an empty list: no other language), not
    ``fresh`` once older than ``STORED_READ_MAX_AGE``; None when there is
    none or it cannot be read now (the call reads the setup itself)."""
    try:
        async with session_scope() as db:
            row = (
                await db.execute(
                    select(
                        CallLanguageRead.languages,
                        CallLanguageRead.opening,
                        (
                            CallLanguageRead.read_at > func.now() - STORED_READ_MAX_AGE
                        ).label("fresh"),
                    ).where(
                        CallLanguageRead.organization_id == organization_id,
                        CallLanguageRead.setup_sha256 == key,
                    )
                )
            ).one_or_none()
    except Exception as exc:
        logger.warning("stored call languages not read (%s)", type(exc).__name__)
        return None
    if row is None:
        return None
    known = get_args(Language)
    found = Languages(c for c in row.languages if c in known)
    found.opening = row.opening if row.opening in known else None
    found.fresh = bool(row.fresh)
    return found


async def store_read(
    organization_id: UUID, key: str, codes: Sequence[str] | None
) -> None:
    """Keep a read for the next call with the same setup (an empty list
    when it allows no other language), and delete up to
    ``EXPIRED_READS_PER_STORE`` rows unused for ``STORED_READ_KEEP``: each
    store deletes more than it adds, so the table holds only the setups of
    the last month. Fails open: logged."""
    opening = getattr(codes, "opening", None)
    expired = (
        select(CallLanguageRead.organization_id, CallLanguageRead.setup_sha256)
        .where(CallLanguageRead.read_at < func.now() - STORED_READ_KEEP)
        .limit(EXPIRED_READS_PER_STORE)
        # Two calls storing at once never wait on each other's rows.
        .with_for_update(skip_locked=True)
    )
    try:
        async with session_scope() as db:
            await db.execute(
                delete(CallLanguageRead).where(
                    tuple_(
                        CallLanguageRead.organization_id,
                        CallLanguageRead.setup_sha256,
                    ).in_(expired)
                )
            )
            insert = pg_insert(CallLanguageRead).values(
                organization_id=organization_id,
                setup_sha256=key,
                languages=list(codes or []),
                opening=opening,
            )
            await db.execute(
                insert.on_conflict_do_update(
                    index_elements=["organization_id", "setup_sha256"],
                    set_={
                        "languages": insert.excluded.languages,
                        "opening": insert.excluded.opening,
                        "read_at": func.now(),
                    },
                )
            )
            await db.commit()
    except Exception as exc:
        logger.warning("call languages not stored (%s)", type(exc).__name__)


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
    "QUIET_WAIT_SECONDS",
    "STORED_READ_MAX_AGE",
    "TEXT_LANGUAGE_CONFIDENCE",
    "TEXT_LANGUAGE_MAX_WORDS",
    "TEXT_LANGUAGE_MIN_WORDS",
    "TEXT_LANGUAGE_WORDS",
    "CallVoices",
    "Languages",
    "OpeningLanguage",
    "SpeechWatch",
    "enough_to_tell",
    "read_languages",
    "setup_key",
    "store_read",
    "stored_read",
    "stt_follows_language",
    "stt_hear_many",
    "text_language",
    "usable_languages",
    "warm_text_languages",
    "when_quiet",
    "without_names",
    "word_count",
]
