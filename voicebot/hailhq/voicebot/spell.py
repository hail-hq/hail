"""Read long spelled codes in groups, the way people say phone numbers.

The prompt wraps codes in ``<spell>...</spell>`` (core prompts, Output rules).
A run of characters in one tag is read as one fast stream, so callers ask to
hear it again. A run of letters and digits longer than ``MAX_GROUP`` becomes
groups of three, the last group two to four characters, one tag each, with a
comma between them for a short pause: 2015550134 is read as 201, 555, 0134,
and SLEE42 as SLE, E42. Spaces in a code split it the same way. An
international number keeps its country code apart: +12015550134 is read as
+1, 201, 555, 0134. A run of digits that is a valid phone number, in the
call's region or as a North American number with its leading 1, is read in
the groups of that number's own format (12015550134 as 1, 201, 555, 0134).
Other digits are read in threes. Codes with other characters (a dash, a dot,
an at sign) are left as written, since those characters are part of what is
said.

Only Cartesia reads the tags: every other voice gets the text without them
(:class:`WithoutSpellTags`), each letter-and-digit code written one character
at a time (201 as 2 0 1), with the grouping commas kept.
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
# An open tag held longer than this is not waited for: speech goes on.
MAX_HELD = 64
# Letters and digits in any script, optionally split by single spaces.
_CODE_TAG = re.compile(r"<spell>(\+?)([^\W_]+(?: [^\W_]+)*)</spell>")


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


def _phone_groups(digits: str, region: str | None) -> list[str] | None:
    """The groups of ``digits`` as a phone number is written: a valid
    number in ``region``, or a North American one with its leading 1. None
    when it is neither, or when its format drops or adds a digit."""
    tries: list[tuple[str, str | None]] = []
    if region:
        tries.append((digits, region))
    if len(digits) == 11 and digits.startswith("1"):
        tries.append(("+" + digits, None))
    for text, where in tries:
        try:
            number = phonenumbers.parse(text, where)
        except phonenumbers.NumberParseException:
            continue
        if not phonenumbers.is_valid_number(number):
            continue
        for style in (
            phonenumbers.PhoneNumberFormat.NATIONAL,
            phonenumbers.PhoneNumberFormat.INTERNATIONAL,
        ):
            parts = re.findall(r"\d+", phonenumbers.format_number(number, style))
            if "".join(parts) == digits:
                return [g for part in parts for g in digit_groups(part)]
    return None


def group_spelled_codes(text: str, region: str | None = None) -> str:
    """Group every long code in ``text``. ``region`` is the call's region,
    for phone numbers written without a country code."""

    def grouped(match: re.Match[str]) -> str:
        plus, code_text = match.group(1), match.group(2)
        if plus and not code_text.replace(" ", "").isdigit():
            return match.group(0)
        if not plus:
            groups = (
                _phone_groups(code_text, region) if code_text.isdigit() else None
            ) or [g for part in code_text.split(" ") for g in digit_groups(part)]
            if len(groups) == 1:
                return match.group(0)
            return ", ".join(f"{OPEN}{g}{CLOSE}" for g in groups)
        digits = code_text.replace(" ", "")
        if len(digits) <= MAX_GROUP:
            return match.group(0)
        if (code := _country_code(digits)) is not None:
            groups = ["+" + code, *digit_groups(digits[len(code) :])]
        else:
            # No known country code: group the digits, "+" on the first.
            groups = digit_groups(digits)
            groups[0] = "+" + groups[0]
        return ", ".join(f"{OPEN}{g}{CLOSE}" for g in groups)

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


def _ready(buf: str) -> int:
    """How much of ``buf`` can go out now: an open tag waits for its close,
    and a tail that may begin a tag waits for the next chunk."""
    opened = buf.rfind(OPEN)
    if opened != -1 and buf.find(CLOSE, opened) == -1 and len(buf) - opened <= MAX_HELD:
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
    dropped = False
    async for chunk in source:
        buf += chunk
        cut = _ready(buf)
        if dropped:
            closed, newer = buf.find(CLOSE), buf.find(OPEN)
            if newer != -1 and (closed == -1 or newer < closed):
                dropped = False
            elif closed != -1:
                buf = buf[:closed] + buf[closed + len(CLOSE) :]
                dropped = False
                cut = _ready(buf)
        if cut:
            out = buf[:cut]
            opened = out.rfind(OPEN)
            if opened != -1 and out.find(CLOSE, opened) == -1:
                dropped = True  # its close tag comes in a later chunk
            yield group_spelled_codes(_balanced(out), region)
            buf = buf[cut:]
    if buf:
        closed, newer = buf.find(CLOSE), buf.find(OPEN)
        if dropped and closed != -1 and (newer == -1 or closed < newer):
            buf = buf[:closed] + buf[closed + len(CLOSE) :]
        # The reply may end inside a tag.
        yield group_spelled_codes(_balanced(buf), region)


def _one_by_one(match: re.Match[str]) -> str:
    plus, code = match.group(1), match.group(2).replace(" ", "")
    return plus + " ".join(code)


def without_tags(text: str) -> str:
    """``text`` for a voice that does not read the tags: a code of letters
    and digits is written one character at a time, so the voice says 201 as
    two, zero, one; the commas between groups stay. A code with other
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
