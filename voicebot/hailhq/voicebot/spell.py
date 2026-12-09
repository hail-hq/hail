"""Read long spelled codes in groups, the way people say phone numbers.

The prompt wraps codes in ``<spell>...</spell>`` (core prompts, Output rules).
A run of characters in one tag is read as one fast stream, so callers ask to
hear it again. A run of letters and digits longer than ``MAX_GROUP`` becomes
groups of three, the last group two to four characters, one tag each, with a
full stop between them for a clear pause: 2015550134 is read as 201. 555.
0134, and SLEE42 as SLE. E42. Voices pause at a full stop and do not name
it; on a test call a comma was too short a pause for a Gemini voice.
Spaces in a code split it the same way. An international number keeps its
country code apart: +12015550134 is read as +1. 201. 555. 0134. A run of
digits that is a valid phone number, in the call's region or as a North
American number with its leading 1, is read in the groups of that number's
own format (12015550134 as 1. 201. 555. 0134), each part whole up to five
digits; so is a valid international number (+44 20 7946 0958). Other
digits are read in threes. The part of an email address before the at sign
is read whole: it is one name. So is a name before the dot of an email
domain (after an at sign) or of a written web address. Codes with other
characters (a dash, a dot, an at sign) are left as written, since those
characters are part of what is said.

Only Cartesia reads the tags: every other voice gets the text without them
(:class:`WithoutSpellTags`), each letter-and-digit code written one character
at a time (201 as 2 0 1), with the full stops between groups kept.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterable, AsyncIterator
from typing import Any, Self

import phonenumbers
from livekit.agents import tts as agents_tts
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS, APIConnectOptions

OPEN, CLOSE = "<spell>", "</spell>"
MAX_GROUP = 4
# Between the groups of one code: every voice pauses at a full stop.
GROUP_SEPARATOR = ". "
# A part of a phone number's own format up to this long is read whole, the
# way people say it (7946 in 020 7946 0958, 12345 in a 5-digit block).
MAX_PHONE_PART = 5
# An open tag held longer than this is not waited for: speech goes on.
MAX_HELD = 64
# Letters and digits in any script, optionally split by single spaces.
_CODE_TAG = re.compile(r"<spell>(\+?)([^\W_]+(?: [^\W_]+)*)</spell>")
# A code followed by this is the part of an email address before the at
# sign (``<spell>slee42</spell> at northgate dot com``): read it whole, as
# grouping it would split one name (sle, e42).
# The words people say for the at sign in the call languages (Wikipedia,
# "At sign", names in other languages, read 2026-12-08). Many say the
# English "at". Many are ordinary words too ("at the front desk", French
# "et"), so a domain must follow: a word or two, then a dot.
_AT_WORDS = (
    "at",
    "ät",
    "et",
    "di",
    "pri",
    "manki",
    "arroba",
    "arobase",
    "a-rond",
    "chiocciola",
    "a commerciale",
    "klammeraffe",
    "apenstaart",
    "snabel-a",
    "zavináč",
    "kukac",
    "małpa",
    "a còng",
    "a móc",
    "собака",
    "кльомба",
    "маймунка",
    "ет",
    "равлик",
    "παπάκι",
    "שטרודל",
    "כרוכית",
    "آت",
    "एट",
    "แอท",
)
# Scripts without spaces between words: no space needs to follow these.
_AT_WORDS_JOINED = ("アットマーク", "アット", "艾特", "골뱅이")
# Dot words in scripts without spaces between words: no space needs to
# come before these.
_DOT_WORDS_JOINED = ("ドット", "点", "닷", "점")
# The spoken "dot" of a domain in the call languages; "." also counts.
_DOT_WORDS = (
    "dot",
    "punto",
    "point",
    "punkt",
    "punt",
    "punct",
    "ponto",
    "pont",
    "tečka",
    "bodka",
    "kropka",
    "piste",
    "prikk",
    "nokta",
    "titik",
    "točka",
    "точка",
    "τελεία",
    "נקודה",
    "نقطة",
    "डॉट",
    *_DOT_WORDS_JOINED,
)
# What can come right after a domain's dot: a word, or a spelled code.
_AFTER_DOT = r"(?=[^\W_]|<)"
# A domain: one to four words or spelled codes, then a dot.
_ITEM = r"(?:<spell>[^<]*</spell>|[^\W_]+)"
_DOMAIN = (
    rf"{_ITEM}(?:[\s-]+{_ITEM}){{0,3}}?"
    r"(?:\s+(?:" + "|".join(re.escape(w) for w in _DOT_WORDS) + r")(?![^\W_])"
    r"|\." + _AFTER_DOT + ")"
)
_EMAIL_AFTER = re.compile(
    r"\s*(?:@|(?:"
    + "|".join(re.escape(w) for w in _AT_WORDS)
    + rf")\s+{_DOMAIN}|(?:"
    + "|".join(re.escape(w) for w in _AT_WORDS_JOINED)
    + rf")\s*{_DOMAIN})",
    re.IGNORECASE,
)
# After a code in a web address: its written dot, then a word or a code.
_WRITTEN_DOT_AFTER = re.compile(r"\." + _AFTER_DOT)
# After a code in an email domain: its spoken or written dot, then a word
# or a code.
# Many dot words are ordinary words too ("Punkt acht Uhr"), so a spoken dot
# counts only after an at sign (:data:`_AT_BEFORE`).
_DOT_AFTER = re.compile(
    r"(?:\s+(?:"
    + "|".join(re.escape(w) for w in _DOT_WORDS)
    + r")(?![^\W_])\s*|\s*(?:"
    + "|".join(re.escape(w) for w in _DOT_WORDS_JOINED)
    + r")\s*|\.)"
    + _AFTER_DOT,
    re.IGNORECASE,
)
# The at sign and its words, for text that may still grow into an address.
_EMAIL_AFTER_FORMS = ("@", *(w + " " for w in _AT_WORDS), *_AT_WORDS_JOINED)
# Words a domain can take before its dot; more means ordinary speech.
_DOMAIN_WORDS = 4
# Before a code in an email domain: the at sign or its word, then up to
# three more words or codes of the domain (at mail dot <spell>x1</spell>).
# A domain's written dot has no space after it: "at home. Code" is two
# sentences, not a domain.
_AT_BEFORE = re.compile(
    r"(?:@|(?<![^\W_])(?:"
    + "|".join(re.escape(w) for w in _AT_WORDS)
    + r")\s+|(?:"
    + "|".join(re.escape(w) for w in _AT_WORDS_JOINED)
    + rf")\s*)(?:{_ITEM}(?:[\s-]+|\.|\s+(?:"
    + "|".join(re.escape(w) for w in _DOT_WORDS)
    + rf")\s+)){{0,{_DOMAIN_WORDS - 1}}}$",
    re.IGNORECASE,
)
# How far back to look for that at sign: a few words of a domain.
_AT_LOOKBACK = 120


def _after_at(before: str) -> bool:
    """Whether a code that comes after ``before`` is in an email domain: an
    at sign or its word comes just before it."""
    return _AT_BEFORE.search(before[-_AT_LOOKBACK:]) is not None


def _may_become_email_after(tail: str) -> bool:
    """Whether ``tail``, the text after a code so far, can still become an
    at sign or one of its spoken words when more text comes."""
    text = tail.lstrip()
    if len(tail) - len(text) > 2:
        return False
    text = text.lower()
    for form in _EMAIL_AFTER_FORMS:
        if len(text) < len(form) and form.startswith(text):
            return True  # the at sign or its word, not complete yet
        if form != "@" and text.startswith(form):
            # The word came: wait for the domain's dot, until the words
            # run past a domain's or a sentence ends.
            rest = text[len(form) :]
            return (
                len(rest.split()) <= _DOMAIN_WORDS + 1
                and re.search(r"[.!?。,;:](?:\s|$)", rest.rstrip(".")) is None
            )
    return False


def digit_groups(digits: str) -> list[str]:
    """``digits`` (or any characters) in groups of three; the last group has
    two to four."""
    if len(digits) <= MAX_GROUP:
        return [digits]
    groups = [digits[i : i + 3] for i in range(0, len(digits), 3)]
    if len(groups[-1]) == 1:
        last = groups.pop()
        groups[-1] += last
    return groups


def _country_code(digits: str) -> str | None:
    """The country calling code of ``+digits``, or None when it has none."""
    try:
        number = phonenumbers.parse("+" + digits, None)
    except phonenumbers.NumberParseException:
        return None
    code = str(number.country_code)
    return code if digits.startswith(code) and len(digits) > len(code) else None


def number_region(*numbers: str | None) -> str | None:
    """The region (like ``US``) of the first of ``numbers`` that has one."""
    for number in numbers:
        if not number:
            continue
        try:
            region = phonenumbers.region_code_for_number(phonenumbers.parse(number))
        except phonenumbers.NumberParseException:
            continue
        if region and region.isalpha() and region != "ZZ":
            return region
    return None


def _local_part(match: re.Match[str]) -> bool:
    """Whether the code tag ``match`` is the part of an email address before
    the at sign: letters, no plus, and an at sign after it. A number before
    " at" (call 2015550134 at nine) is still a number."""
    return (
        not match.group(1)
        and not match.group(2).replace(" ", "").isdigit()
        and _EMAIL_AFTER.match(match.string, match.end()) is not None
    )


def _domain_part(match: re.Match[str], before: str = "") -> bool:
    """Whether the code tag ``match`` is a name in an email domain (at
    <spell>ngdental22</spell> dot com) or a web address
    (<spell>ngdental22</spell>.com): letters, no plus, and a dot after it,
    then a word. A spoken dot counts only after an at sign. ``before``: the
    text that came before ``match.string`` (a stream's earlier chunks). A
    name is read whole, like the part before the at sign."""
    if match.group(1) or match.group(2).replace(" ", "").isdigit():
        return False
    at = _after_at(before + match.string[: match.start()])
    after = _DOT_AFTER if at else _WRITTEN_DOT_AFTER
    return after.match(match.string, match.end()) is not None


def _may_become_dot_after(tail: str, spoken: bool) -> bool:
    """Whether ``tail``, the text after a code so far, can still become a
    domain's dot and the word after it when more text comes. ``spoken``:
    whether a spoken dot counts (the code follows an at sign)."""
    if tail in ("", "."):
        return True
    if not spoken:
        return False
    text = tail.lstrip()
    if len(tail) - len(text) > 2:
        return False
    text = text.lower()
    if text == ".":
        return True
    for word in (*_DOT_WORDS, *_DOT_WORDS_JOINED):
        if len(text) < len(word) and word.startswith(text):
            return True  # the dot's word, not complete yet
        if text.startswith(word) and text[len(word) :].strip() == "":
            return len(text) - len(word) <= 2  # the word after it can come
    return False


def _phone_parts(parts: list[str]) -> list[str]:
    """A phone number's format parts, each read whole up to
    ``MAX_PHONE_PART`` digits; a longer part in threes."""
    return [
        g
        for part in parts
        for g in ([part] if len(part) <= MAX_PHONE_PART else digit_groups(part))
    ]


def _format_parts(
    text: str, region: str | None, digits: str, *styles: int
) -> list[str] | None:
    """The digit parts of ``text`` as a valid phone number is written in
    the first of ``styles`` whose parts join to ``digits``, else None."""
    try:
        number = phonenumbers.parse(text, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(number):
        return None
    for style in styles:
        parts = re.findall(r"\d+", phonenumbers.format_number(number, style))
        if "".join(parts) == digits:
            return parts
    return None


def _phone_groups(digits: str, region: str | None) -> list[str] | None:
    """The groups of ``digits`` as a phone number is written: a valid
    number in ``region``, or a North American one with its leading 1. None
    when it is neither, or when its format drops or adds a digit."""
    national = phonenumbers.PhoneNumberFormat.NATIONAL
    international = phonenumbers.PhoneNumberFormat.INTERNATIONAL
    parts = None
    if region:
        parts = _format_parts(digits, region, digits, national, international)
    if parts is None and len(digits) == 11 and digits.startswith("1"):
        parts = _format_parts("+" + digits, None, digits, national, international)
    return _phone_parts(parts) if parts is not None else None


def _international_groups(digits: str) -> list[str] | None:
    """The groups of ``+digits``, the country code first, as the number is
    written (+44 20 7946 0958). None when it is not a valid number."""
    parts = _format_parts(
        "+" + digits, None, digits, phonenumbers.PhoneNumberFormat.INTERNATIONAL
    )
    if parts is None or len(parts) < 2:
        return None
    return ["+" + parts[0], *_phone_parts(parts[1:])]


def group_spelled_codes(text: str, region: str | None = None, before: str = "") -> str:
    """Group every long code in ``text``. ``region`` is the call's region,
    for phone numbers written without a country code. ``before`` is the
    text said just before ``text``, for an at sign there."""

    def grouped(match: re.Match[str]) -> str:
        plus, code_text = match.group(1), match.group(2)
        if plus and not code_text.replace(" ", "").isdigit():
            return match.group(0)
        if _local_part(match) or _domain_part(match, before):
            return match.group(0)
        if not plus:
            joined = code_text.replace(" ", "")
            groups = (_phone_groups(joined, region) if joined.isdigit() else None) or [
                g for part in code_text.split(" ") for g in digit_groups(part)
            ]
            if len(groups) == 1:
                return match.group(0)
            return GROUP_SEPARATOR.join(f"{OPEN}{g}{CLOSE}" for g in groups)
        digits = code_text.replace(" ", "")
        if len(digits) <= MAX_GROUP:
            return match.group(0)
        if (phone := _international_groups(digits)) is not None:
            groups = phone
        elif (code := _country_code(digits)) is not None:
            groups = ["+" + code, *digit_groups(digits[len(code) :])]
        else:
            # No known country code: group the digits, "+" on the first.
            groups = digit_groups(digits)
            groups[0] = "+" + groups[0]
        return GROUP_SEPARATOR.join(f"{OPEN}{g}{CLOSE}" for g in groups)

    return _CODE_TAG.sub(grouped, text)


_TAG = re.compile(r"</?spell>")


def _balanced(text: str) -> str:
    """``text`` without tag markers that have no partner: an open tag not
    closed before the next open tag, or a close tag with no open one."""
    out: list[str] = []
    open_at: int | None = None  # index in ``out`` of the open marker
    last = 0
    for match in _TAG.finditer(text):
        out.append(text[last : match.start()])
        last = match.end()
        if match.group() == OPEN:
            if open_at is not None:
                out[open_at] = ""
            open_at = len(out)
            out.append(OPEN)
        elif open_at is not None:
            open_at = None
            out.append(CLOSE)
    if open_at is not None:
        out[open_at] = ""
    out.append(text[last:])
    return "".join(out)


def _tag_start(buf: str) -> int:
    """The length of the tail of ``buf`` that may begin a tag marker."""
    for size in range(min(len(CLOSE) - 1, len(buf)), 0, -1):
        tail = buf[-size:]
        if OPEN.startswith(tail) or CLOSE.startswith(tail):
            return size
    return 0


def _ready(buf: str, before: str = "") -> int:
    """How much of ``buf`` can go out now: an open tag waits for its close,
    a closed tag waits until the text after it shows whether it is the
    start of an email address or a name before a domain's dot, and a tail
    that may begin a tag waits for the next chunk."""
    opened = buf.rfind(OPEN)
    if opened != -1 and len(buf) - opened <= MAX_HELD:
        closed = buf.find(CLOSE, opened)
        if closed == -1:
            return opened
        code = _CODE_TAG.fullmatch(buf, opened, closed + len(CLOSE))
        if (
            code is not None
            and not code.group(1)
            and not code.group(2).replace(" ", "").isdigit()
            and (
                _may_become_email_after(buf[closed + len(CLOSE) :])
                or _may_become_dot_after(
                    buf[closed + len(CLOSE) :], _after_at(before + buf[:opened])
                )
            )
        ):
            return opened
    return len(buf) - _tag_start(buf)


async def group_spelled_stream(
    source: AsyncIterable[str], region: str | None = None
) -> AsyncIterator[str]:
    """Streaming :func:`group_spelled_codes`; plain text is not delayed.

    An open tag held past ``MAX_HELD`` goes out without its marker, and its
    close tag is dropped when it comes: the voice never gets half a tag. A
    newer open tag before that close owns it: the old tag never closed."""
    buf = ""
    sent = ""  # the end of the text already sent, for an at sign there
    dropped = False
    async for chunk in source:
        buf += chunk
        cut = _ready(buf, sent)
        if dropped:
            closed, newer = buf.find(CLOSE), buf.find(OPEN)
            if newer != -1 and (closed == -1 or newer < closed):
                dropped = False
            elif closed != -1:
                buf = buf[:closed] + buf[closed + len(CLOSE) :]
                dropped = False
                cut = _ready(buf, sent)
        if cut:
            out = buf[:cut]
            opened = out.rfind(OPEN)
            if opened != -1 and out.find(CLOSE, opened) == -1:
                dropped = True  # its close tag comes in a later chunk
            yield group_spelled_codes(_balanced(out), region, sent)
            sent = (sent + out)[-_AT_LOOKBACK:]
            buf = buf[cut:]
    if buf:
        closed, newer = buf.find(CLOSE), buf.find(OPEN)
        if dropped and closed != -1 and (newer == -1 or closed < newer):
            buf = buf[:closed] + buf[closed + len(CLOSE) :]
        # The reply may end inside a tag.
        yield group_spelled_codes(_balanced(buf), region, sent)


def _one_by_one(match: re.Match[str]) -> str:
    plus, code = match.group(1), match.group(2).replace(" ", "")
    return plus + " ".join(code)


def without_tags(text: str) -> str:
    """``text`` for a voice that does not read the tags: a code of letters
    and digits is written one character at a time, so the voice says 201 as
    two, zero, one; the full stops between groups stay. A code with other
    characters (a dot, a dash) and unpaired markers lose only the markers."""
    return _TAG.sub("", _CODE_TAG.sub(_one_by_one, text))


class WithoutSpellTags(agents_tts.TTS):
    """A voice that does not read ``<spell>`` tags (every provider but
    Cartesia) gets its text without them, so it never says the markers.
    Set on each voice, not on the call: a backup voice can take over
    mid-call, and the backup chain sends it the same text."""

    def __init__(self, tts: agents_tts.TTS) -> None:
        super().__init__(
            capabilities=tts.capabilities,
            sample_rate=tts.sample_rate,
            num_channels=tts.num_channels,
        )
        self._wrapped = tts
        self._label = tts.label
        # LiveKit listens for these on the session's voice (agent_activity):
        # an error that never reaches it leaves the agent silent on the line.
        tts.on("metrics_collected", self._on_metrics_collected)
        tts.on("error", self._on_error)

    def __getattr__(self, name: str) -> Any:
        # Anything else (a voice's ``voice``, its options) reads from the
        # voice it wraps, so code that inspects a voice sees the real one.
        try:
            wrapped = object.__getattribute__(self, "_wrapped")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(wrapped, name)

    class Markup(agents_tts.TTS.Markup):
        # A pass-through speaks the markup of the voice it wraps.
        def _provider_key(self) -> str:
            assert isinstance(self._tts, WithoutSpellTags)
            return self._tts._wrapped.markup._provider_key()

    @property
    def model(self) -> str:
        return self._wrapped.model

    @property
    def provider(self) -> str:
        return self._wrapped.provider

    def synthesize(
        self,
        text: str,
        *,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> agents_tts.ChunkedStream:
        return self._wrapped.synthesize(without_tags(text), conn_options=conn_options)

    def stream(
        self, *, conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS
    ) -> Any:
        return _StreamWithoutTags(self._wrapped.stream(conn_options=conn_options))

    def prewarm(self) -> None:
        self._wrapped.prewarm()

    def _set_expressive(self, enabled: bool) -> None:
        super()._set_expressive(enabled)
        self._wrapped._set_expressive(enabled)

    def _on_metrics_collected(self, *args: Any, **kwargs: Any) -> None:
        self.emit("metrics_collected", *args, **kwargs)

    def _on_error(self, *args: Any, **kwargs: Any) -> None:
        self.emit("error", *args, **kwargs)

    async def aclose(self) -> None:
        self._wrapped.off("metrics_collected", self._on_metrics_collected)
        self._wrapped.off("error", self._on_error)
        await self._wrapped.aclose()


class _StreamWithoutTags:
    """The wrapped voice's stream, given its text through
    :func:`without_tags`. A tag split across chunks is held until it is
    whole."""

    def __init__(self, stream: agents_tts.SynthesizeStream) -> None:
        self._stream = stream
        self._held = ""

    def push_text(self, text: str) -> None:
        text = self._held + text
        # A code is spelled out only once its close tag is here.
        cut = _ready(text)
        self._held = text[cut:]
        if out := without_tags(text[:cut]):
            self._stream.push_text(out)

    def _release(self) -> None:
        if out := without_tags(self._held):
            self._stream.push_text(out)
        self._held = ""

    def flush(self) -> None:
        self._release()
        self._stream.flush()

    def end_input(self) -> None:
        self._release()
        self._stream.end_input()

    async def __aenter__(self) -> Self:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._stream.__aexit__(*exc)

    def __aiter__(self) -> Any:
        return self._stream.__aiter__()

    def __getattr__(self, name: str) -> Any:
        # Everything else (timing, spans, aclose) is the wrapped stream's.
        return getattr(self._stream, name)
