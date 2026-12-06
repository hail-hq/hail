"""Read long spelled codes in groups, the way people say phone numbers.

The prompt wraps codes in ``<spell>...</spell>`` (core prompts, Output rules).
A run of characters in one tag is read as one fast stream, so callers ask to
hear it again. A run of letters and digits longer than ``MAX_GROUP`` becomes
groups of three, the last group two to four characters, one tag each, with a
comma between them for a short pause: 2015550134 is read as 201, 555, 0134,
and SLEE42 as SLE, E42. Spaces in a code split it the same way. An
international number keeps its country code apart: +12015550134 is read as
+1, 201, 555, 0134. Codes with other characters (a dash, a dot, an at sign)
are left as written, since those characters are part of what is said.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterable, AsyncIterator

import phonenumbers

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


def group_spelled_codes(text: str) -> str:
    def grouped(match: re.Match[str]) -> str:
        plus, code_text = match.group(1), match.group(2)
        if plus and not code_text.replace(" ", "").isdigit():
            return match.group(0)
        if not plus:
            groups = [g for part in code_text.split(" ") for g in digit_groups(part)]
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


def _ready(buf: str) -> int:
    """How much of ``buf`` can go out now: an open tag waits for its close,
    and a tail that may begin a tag waits for the next chunk."""
    opened = buf.rfind(OPEN)
    if opened != -1 and buf.find(CLOSE, opened) == -1:
        return opened if len(buf) - opened <= MAX_HELD else len(buf)
    for size in range(min(len(OPEN) - 1, len(buf)), 0, -1):
        if OPEN.startswith(buf[-size:]):
            return len(buf) - size
    return len(buf)


async def group_spelled_stream(source: AsyncIterable[str]) -> AsyncIterator[str]:
    """Streaming :func:`group_spelled_codes`; plain text is not delayed.

    An open tag held past ``MAX_HELD`` goes out without its marker, and its
    close tag is dropped when it comes: the voice never gets half a tag."""
    buf = ""
    dropped = False
    async for chunk in source:
        buf += chunk
        cut = _ready(buf)
        if dropped:
            closed = buf.find(CLOSE)
            if closed != -1:
                buf = buf[:closed] + buf[closed + len(CLOSE) :]
                dropped = False
                cut = _ready(buf)
            else:
                # Hold back a tail that may begin the close tag.
                for size in range(min(len(CLOSE) - 1, cut), 0, -1):
                    if CLOSE.startswith(buf[cut - size : cut]):
                        cut -= size
                        break
        if cut:
            out = buf[:cut]
            opened = out.rfind(OPEN)
            if opened != -1 and out.find(CLOSE, opened) == -1:
                dropped = True  # its close tag comes in a later chunk
            yield group_spelled_codes(_balanced(out))
            buf = buf[cut:]
    if buf:
        if dropped:
            buf = buf.replace(CLOSE, "", 1)
        # The reply may end inside a tag.
        yield group_spelled_codes(_balanced(buf))
