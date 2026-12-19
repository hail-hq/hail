"""Closest product codes: what to offer when a spoken code matches none.

Speech recognition mishears codes. A caller says "NG M2R 4000 LV" in two
sentences, the recognizer writes "NGT", then "400, l v", and no piece holds
those words. ``CodeBook.closest`` compares what was said with the
workspace's serial ID tags (``knowledge_tag_values``, written by the
automatic tagging step and by people, see ``tags``) and returns the codes
it most likely meant, so the agent can ask "Do you mean ...?" and the
search can bring their pieces.

No model call: a code is split into letter and digit parts ("ngm2r4000lv"
is ng, m, 2, r, 4000, lv), and each code is aligned, part by part and in
order, with the parts of the message (``_score``). Every part of the code
counts, so a code whose parts were all said ranks above a longer one with
parts nobody said. Digit parts weigh double (people say numbers more
clearly than letters, and they set the model apart), and a digit part that
starts the other ("400" and "4000") still counts a lot: a recognizer that
writes numbers as digits often drops or adds a zero ("four hundred" for
"four thousand"). A few spoken letters ("l v") may form one part ("lv").

A code with no letter part (an article number such as "4711-2030") is
compared digit by digit with the numbers said, and is offered only when it
has at least ``_MIN_BARE_DIGITS`` digits and one digit at most is wrong: a
shorter number is mostly a price or a count.

Only codes with a digit part near one of the message's digit parts are
scored, so a workspace with thousands of codes stays fast. A message with
no number of two digits or more gets no suggestions: a single digit is
mostly a count ("3 units").

A decimal or thousands mark between two digits ("5.8", "5,8", "2,500") is
dropped before the message is split, as the key drops it: "5.8 MST" is the
number "58" of "X-5.8MST", not two single digits. A dash, slash or colon
stays a break ("X7-4000", "12:30"): it parts a code's numbers when said.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
from uuid import UUID

import regex
from hailhq.core.models import KnowledgeDocumentTag, KnowledgeTagValue
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "MAX_SUGGESTIONS",
    "MIN_SCORE",
    "CodeBook",
    "load_code_book",
]

# Codes offered at most for one message.
MAX_SUGGESTIONS = 3
# Lowest score of a suggestion (1.0 is every part said exactly).
MIN_SCORE = 0.5
# Suggestions are at most this far below the best one.
_SPREAD = 0.2
# A code that scores this is said in full: nothing to suggest.
_EXACT = 0.999
# Digit parts weigh this much more than letter parts.
_DIGIT_WEIGHT = 2.0
# Cost of a message part inside a code that matches no part of it.
_INNER_GAP = 0.3
# A code part may match this many neighbouring message parts joined ("l v").
_JOIN_PARTS = 3
# A word longer than this with no digit is not part of a code: it breaks a match.
_MAX_PART_CHARS = 10
# Message parts kept around each digit part (the rest cannot be in a code
# that holds that digit part).
_CONTEXT_PARTS = 8
# A digit part that starts another one scores up to this.
_PREFIX_DIGITS = 0.8
# A letter part of the code counts as heard at this score or better (one
# wrong letter in three). A suggestion needs one, or two of the code's
# numbers in order (``_shape_heard``): a number alone ("30 units") is no code.
_LETTER_HEARD = 2 / 3
# Work bounds for one message, whatever its length or the catalogue's
# size: the distinct numbers looked at, the stretches scored per code, and
# the codes scored.
_MAX_NUMBERS = 8
_MAX_WINDOWS = 4
_MAX_SCORED = 400
# A message needs a number of at least this many digits for suggestions: a
# single digit is mostly a count ("3 units"), not a code.
_MIN_DIGITS = 2
# A code with no letter part needs this many digits to be offered: a
# shorter number said is mostly a price or a count.
_MIN_BARE_DIGITS = 5

_WORD = regex.compile(r"[\p{L}\p{M}\p{N}]+")
_PART = regex.compile(r"\p{N}+|[\p{L}\p{M}]+")
# What one number, time or date may hold between its digits ("2,500",
# "12:30", "12/30", "12-30").
_NUMBER_MARK = regex.compile(r"[.,:'’/\p{Pd}]")
# A decimal or thousands mark with a digit on each side ("5.8", "2,500",
# "2'500"): one number. Three digits at most follow it: four or more after
# the mark are the next number of a code ("X7.4000") or a list ("4000,5000").
# A dash, slash or colon parts two numbers of a code ("X7-4000"), so it
# stays.
_MARK_IN_NUMBER = regex.compile(r"(?<=\p{N})[.,'’](?=\p{N}{1,3}(?!\p{N}))")
# What may stand between a letter and its number said apart ("S 4000").
# No period: it also ends "9 p.m." before the next sentence's number.
_GAP = regex.compile(r"[\s\p{Pd}]+")
_APOSTROPHES = ("'", "’")
# A letter spelled out on its own ("the S version"), not the end of a word cut
# by an apostrophe ("IT'S").
_SPELLED_LETTER = regex.compile(
    r"(?<![\p{L}\p{M}\p{N}])(?<![\p{L}\p{M}]['’])\p{Lu}(?![\p{L}\p{M}\p{N}])"
)
_BREAK = "\x00"


def _parts(key: str) -> list[str]:
    return _PART.findall(key)


def _splits(key: str, display: str) -> tuple[tuple[str, ...], ...]:
    """The ways to split a code into parts: the key's, and the display
    spelling's when it spells the same key with more parts. The key drops
    the dashes, which fuses a brand prefix with the next letters
    ("QRV-X7P" keys as "qrvx7p", one letter part "qrvx"), so a caller who
    says only "X7" hears none of the key's letters; a caller who says the
    code as one word ("qrvx7p") matches the key's parts. A period between
    two digits may be a decimal mark ("5.8MST", one number) or part two
    numbers ("X7.4000", said "X7 4000"), so the display gives both
    splits."""
    by_key = tuple(_parts(key))
    out = [by_key]
    for spelling in (_one_number(display), unicodedata.normalize("NFKC", display)):
        by_display = tuple(
            p for word in _WORD.findall(spelling.casefold()) for p in _parts(word)
        )
        if "".join(by_display) == key and by_display not in out:
            out.append(by_display)
    return tuple(out)


def _one_number(text: str) -> str:
    """``text`` in NFKC form, each number written with a decimal or
    thousands mark inside ("5.8", "2,500") as one run of digits, as a key
    writes it."""
    return _MARK_IN_NUMBER.sub("", unicodedata.normalize("NFKC", text))


def _message_parts(text: str) -> list[str]:
    """The letter and digit parts of ``text``, lower case, in NFKC form.
    A long word with no digit becomes a break, which no code part matches;
    a long word with digits is a code written without dashes
    ("ngm2r4000lv")."""
    out: list[str] = []
    for word in _WORD.findall(_one_number(text).casefold()):
        long_word = len(word) > _MAX_PART_CHARS and not any(c.isdigit() for c in word)
        out.extend([_BREAK] if long_word else _parts(word))
    return out


def _code_pairs(text: str) -> set[tuple[str, str]]:
    """The neighbouring parts of ``text`` that can be a piece of a code: two
    parts of one word ("X7"), one capital letter and the number right
    after it ("X 7"), and two numbers said one after the other ("7 4000").
    Speech recognition writes a spelled letter as a capital, and a plain
    word or its end in lower case ("a 4000 watt unit", "it's 4000"); the
    end of a word cut by an apostrophe never counts ("IT'S 4000"), nor does
    a longer word ("5 PM 30 units"). One number, time or date with a mark
    inside ("2,500", "12:30", "12-30") is no pair: a decimal or thousands
    mark makes it one part (``_one_number``)."""
    text = _one_number(text)
    out: set[tuple[str, str]] = set()
    last, end, cut = "", 0, False
    for word in _WORD.finditer(text):
        parts = _parts(word.group())
        out.update((a.casefold(), b.casefold()) for a, b in pairwise(parts))
        between = text[end : word.start()]
        if last and _is_digits(parts[0]):
            if _is_digits(last):
                joined = not _NUMBER_MARK.fullmatch(between)
            else:
                spelled = len(last) == 1 and last.isupper() and not cut
                joined = spelled and bool(_GAP.fullmatch(between))
            if joined:
                out.add((last.casefold(), parts[0]))
        cut = bool(last) and between in _APOSTROPHES
        last, end = parts[-1], word.end()
    return out


def _close_pairs(text: str) -> set[tuple[str, str]]:
    """The neighbouring parts of ``text`` written together: in one word
    ("5.8MST", once ``_one_number`` joined the number), or apart by spaces or
    a dash only ("5.8 MST", "EVC 7.2"). A period, comma or question mark
    between them ends a sentence or a list item, so they are no pair."""
    text = _one_number(text)
    out: set[tuple[str, str]] = set()
    last, end = "", 0
    for word in _WORD.finditer(text):
        parts = [p.casefold() for p in _parts(word.group())]
        out.update(pairwise(parts))
        if last and _GAP.fullmatch(text[end : word.start()]):
            out.add((last, parts[0]))
        last, end = parts[-1], word.end()
    return out


def _spans(text: str, part: str) -> list[tuple[int, int]]:
    """Where ``part`` occurs in ``text``: (start, end) of each."""
    out: list[tuple[int, int]] = []
    at = text.find(part)
    while part and at >= 0:
        out.append((at, at + len(part)))
        at = text.find(part, at + 1)
    return out


def _distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(
                min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb))
            )
        previous = current
    return previous[-1]


def _is_digits(part: str) -> bool:
    return part[:1].isdigit()


@lru_cache(maxsize=65536)
def _similarity(said: str, code: str) -> float:
    """How alike a message part and a code part are, from 0 to 1."""
    if said == _BREAK or _is_digits(said) != _is_digits(code):
        return 0.0
    if said == code:
        return 1.0
    longest = max(len(said), len(code))
    if _is_digits(code):
        if code.startswith(said) or said.startswith(code):
            return _PREFIX_DIGITS * (min(len(said), len(code)) / longest) ** 0.5
        return 0.5 * max(0.0, 1 - _distance(said, code) / longest)
    return max(0.0, 1 - _distance(said, code) / longest)


def _weight(part: str) -> float:
    return _DIGIT_WEIGHT if _is_digits(part) else 1.0


def _score(said: Sequence[str], code: Sequence[str]) -> float:
    """How well ``code`` appears in ``said``, from 0 to 1: every code part
    matched to message parts in order (or skipped, scoring 0), the message
    before and after the code free, a message part inside it costing
    ``_INNER_GAP``. Weighted by part, divided by the code's total weight."""
    n, m = len(said), len(code)
    none = float("-inf")
    best = [[none] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        best[i][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            here = best[i][j]
            if here == none:
                continue
            if j < m:
                part = code[j]
                best[i][j + 1] = max(best[i][j + 1], here)
                joined = ""
                for k in range(1, _JOIN_PARTS + 1):
                    if i + k > n:
                        break
                    piece = said[i + k - 1]
                    if piece == _BREAK or _is_digits(piece) != _is_digits(part):
                        break
                    joined += piece
                    value = here + _weight(part) * _similarity(joined, part)
                    best[i + k][j + 1] = max(best[i + k][j + 1], value)
            if i < n and 0 < j < m and here - _INNER_GAP > best[i + 1][j]:
                best[i + 1][j] = here - _INNER_GAP
    total = sum(_weight(p) for p in code)
    return max(best[i][m] for i in range(n + 1)) / total if total else 0.0


def _closeness(said: str, code: str) -> int | None:
    """How near two digit parts are, to score the code at all: 0 the same,
    1 one starts the other, 2 one digit apart; None when not near."""
    if said == code:
        return 0
    if code.startswith(said) or said.startswith(code):
        return 1
    return 2 if _distance(said, code) <= 1 else None


def _near(said: str, code: str) -> bool:
    """Whether two digit parts are close enough to score the code at all."""
    return _closeness(said, code) is not None


@dataclass(frozen=True)
class _Code:
    key: str
    display: str
    parts: tuple[str, ...]
    # The ways to split it into parts (``_splits``), the key's first.
    splits: tuple[tuple[str, ...], ...]
    digits: tuple[str, ...]
    # The code's parts joined ("ngm2r4000lv"): what a full mention spells.
    spelled: str
    # No letter part: compared digit by digit (``_bare_score``).
    bare: bool


class CodeBook:
    """A workspace's serial IDs: ``(key, display spelling)`` pairs, the key
    as ``tags.tag_key`` writes it."""

    def __init__(self, codes: Iterable[tuple[str, str]]) -> None:
        self._codes: list[_Code] = []
        for key, display in codes:
            parts = tuple(_parts(key))
            # A one-digit part ("4" in "M4T") starts half the numbers said:
            # it never makes a code near, or it would fill ``_MAX_SCORED``.
            digits = tuple(p for p in parts if _is_digits(p) and len(p) >= _MIN_DIGITS)
            bare = all(_is_digits(p) for p in parts)
            if bare and sum(map(len, parts)) < _MIN_BARE_DIGITS:
                continue
            if digits:
                self._codes.append(
                    _Code(
                        key,
                        display,
                        parts,
                        _splits(key, display),
                        digits,
                        "".join(parts),
                        bare,
                    )
                )

    def __len__(self) -> int:
        return len(self._codes)

    def closest(self, text: str) -> list[str]:
        """The display spellings of the codes ``text`` most likely meant,
        best first, at most ``MAX_SUGGESTIONS``. Empty when ``text`` has no
        digit, names its only code in full, or nothing is close."""
        said = _message_parts(text)
        pairs = _code_pairs(text)
        close = _close_pairs(text)
        numbers = _numbers(said)
        named = False
        # A code said in full needs no suggestion, but another code in the
        # same text still may (a call turn joins the caller's last
        # sentences): the words that spelled it become breaks, and the rest
        # of the text is ranked again.
        while numbers and self._codes:
            full, short = self._rank(said, numbers, pairs, close)
            if not full:
                break
            marked = _mark(said, full)
            if marked == said:
                return []
            named = True
            said = marked
            numbers = _numbers(said)
        else:
            return []
        # The codes heard by their key's letters come first. The short forms
        # ("X7 4000", "act 7 4000") count only when there is no such code, or
        # when a stray letter (the "s" of "it's") is all that was heard of
        # it. After a code said in full, a short form mostly means that code:
        # asking which one is meant would ask for it again.
        spelled = {m.casefold() for m in _SPELLED_LETTER.findall(text)}
        # The core of a code ("EVC 3.6") counts here too: after a code said
        # in full, only these codes are offered.
        _, by_key = self._rank(said, numbers, close=close)
        codes = _best(by_key)
        if not named and not any(_clearly_heard(said, c, spelled) for c in codes):
            # "X7 4000" says the X: a code that fits only its numbers is not
            # meant.
            lettered = [
                (s, c)
                for s, c in short
                if any(_letter_on_number(said, parts, pairs) for parts in c.splits)
            ]
            codes = _best(lettered or short)
        return [c.display for c in codes]

    def named(self, text: str) -> list[str]:
        """The display spellings of the codes ``text`` names in full, the
        one it names last first: a caller who corrects a code means the new
        one. A code named only inside a longer code it names (a family code
        inside a model code) is left out: the longer code is the one
        meant."""
        said = _message_parts(text)
        pairs = _code_pairs(text)
        spoken = "".join(said)
        numbers = _numbers(said)
        full: set[str] = set()
        while numbers and self._codes:
            found, _ = self._rank(said, numbers, pairs)
            if not found - full:
                break
            full |= found
            said = _mark(said, found)
            numbers = _numbers(said)
        named = [c for c in self._codes if c.spelled in full]
        spans = {c.spelled: _spans(spoken, c.spelled) for c in named}

        def own_spans(code: str) -> list[tuple[int, int]]:
            """Where ``code`` is said on its own, not inside a longer code
            named here."""
            return [
                (a, b)
                for a, b in spans[code]
                if not any(
                    len(other) > len(code) and start <= a and b <= end
                    for other in spans
                    for start, end in spans[other]
                )
            ]

        own = {c.spelled: own_spans(c.spelled) for c in named}
        kept = [c for c in named if own[c.spelled] or not spans[c.spelled]]
        kept.sort(
            key=lambda c: max((a for a, _ in own[c.spelled]), default=-1),
            reverse=True,
        )
        return [c.display for c in kept]

    def _rank(
        self,
        said: list[str],
        numbers: list[str],
        pairs: set[tuple[str, str]] | None = None,
        close: set[tuple[str, str]] | None = None,
    ) -> tuple[set[str], list[tuple[float, _Code]]]:
        """The codes ``said`` names in full (``_Code.spelled``), and the
        other codes close enough to suggest, with their scores. With
        ``pairs`` (the message's ``_code_pairs``), the written spelling's
        parts and two numbers in order count too, not only the letters of
        the key (``_shape_heard``)."""
        # The nearest codes first, so the cap never depends on row order.
        near: list[tuple[int, _Code]] = []
        for code in self._codes:
            ranks = [
                r
                for s in numbers
                for d in code.digits
                if (r := _closeness(s, d)) is not None
            ]
            if ranks:
                near.append((min(ranks), code))
        near.sort(key=lambda n: n[0])
        full: set[str] = set()
        scored: list[tuple[float, _Code]] = []
        for _, code in near[:_MAX_SCORED]:
            if code.bare:
                score = _bare_score(said, code.spelled)
            else:
                windows = _windows(said, code.digits, numbers)
                splits = code.splits[:1] if pairs is None else code.splits
                if not any(
                    _letters_heard(w, code.parts)
                    or (pairs is not None and _shape_heard(w, splits, pairs))
                    for w in windows
                ):
                    continue
                score = max(_score(w, parts) for w in windows for parts in splits)
            if score >= _EXACT:
                full.add(code.spelled)
            elif score >= MIN_SCORE or (
                close is not None
                and not code.bare
                and any(
                    _core_heard(w, parts, close) for w in windows for parts in splits
                )
            ):
                scored.append((score, code))
        return full, scored


def _numbers(said: Sequence[str]) -> list[str]:
    """The distinct numbers of ``said`` long enough to be part of a code,
    at most ``_MAX_NUMBERS``."""
    return list(
        dict.fromkeys(
            p for p in said if p != _BREAK and _is_digits(p) and len(p) >= _MIN_DIGITS
        )
    )[:_MAX_NUMBERS]


def _runs(said: Sequence[str], chars: int) -> Iterator[tuple[int, int, str]]:
    """Each stretch of neighbouring parts of ``said`` with no break, at most
    ``chars`` characters joined: (start, end, the parts joined)."""
    for i in range(len(said)):
        joined = ""
        for j in range(i, len(said)):
            if said[j] == _BREAK or len(joined) + len(said[j]) > chars:
                break
            joined += said[j]
            yield i, j + 1, joined


def _mark(said: list[str], spelled: set[str]) -> list[str]:
    """``said`` with the parts that spell one of the ``spelled`` codes in
    full ("ng k 40 00 lv") turned into breaks; the other parts stay, even
    the same numbers in another code."""
    out = list(said)
    for start, end, joined in _runs(said, max(map(len, spelled))):
        if joined in spelled:
            out[start:end] = [_BREAK] * (end - start)
    return out


def _bare_score(said: Sequence[str], spelled: str) -> float:
    """How well a code of digits only appears in ``said``: neighbouring
    numbers joined ("4711 2030"), one wrong digit allowed. 1.0 is exact;
    0 when two digits or more are wrong."""
    best = 0.0
    for _, _, joined in _runs(said, len(spelled) + 1):
        if not joined.isdigit():
            continue
        wrong = _distance(joined, spelled)
        if wrong <= 1:
            best = max(best, 1 - wrong / max(len(joined), len(spelled)))
    return best


def _best(scored: list[tuple[float, _Code]]) -> list[_Code]:
    """The codes to offer, best first: close to the best score, at most
    ``MAX_SUGGESTIONS``."""
    ranked = sorted(scored, key=lambda s: -s[0])[:MAX_SUGGESTIONS]
    return [c for s, c in ranked if s >= ranked[0][0] - _SPREAD]


def _clearly_heard(said: Sequence[str], code: _Code, spelled: set[str]) -> bool:
    """Whether ``said`` has a letter part of the code's key that is no stray
    letter: more than one letter, one letter beside a number ("X7S 4000"), or
    one of the ``spelled`` letters ("the S version"), not the "s" of "it's
    the act 7 4000". A code with no letters is heard by its long number."""
    if code.bare or spelled.intersection(code.parts):
        return True
    if _letters_heard(said, [p for p in code.parts if len(p) > 1]):
        return True
    return any(
        (a in code.parts and not _is_digits(a) and _is_digits(b))
        or (b in code.parts and not _is_digits(b) and _is_digits(a))
        for a, b in pairwise(said)
    )


def _shape_heard(
    said: Sequence[str],
    splits: Sequence[Sequence[str]],
    pairs: set[tuple[str, str]],
) -> bool:
    """Whether ``said`` holds more of a code than one of its numbers, when no
    letter part of its key was heard: two of its numbers in order, or a
    letter part right before its exact number ("X7", "S 4000"). That letter
    is mostly one that only the written spelling sets apart (the "s" of
    "NG-S4000"), much like a plain word, so it does not count elsewhere
    ("it's 4000 watts")."""
    return any(
        _digits_in_order(said, parts, pairs) or _letter_on_number(said, parts, pairs)
        for parts in splits
    )


def _letter_on_number(
    said: Sequence[str], code: Sequence[str], pairs: set[tuple[str, str]]
) -> bool:
    """Whether ``said`` has a letter part of ``code`` and the number after
    it, both exactly, right after each other ("S4000", "S 4000"). One digit
    is little to go by ("the M4, 12 kilometres"): then ``said`` must have a
    longer number of the code too ("X7 4000")."""
    in_code = {p for p in pairwise(code) if _is_digits(p[1])}
    longer = any(p in said for p in code if _is_digits(p) and len(p) >= _MIN_DIGITS)
    return any(
        pair in in_code and pair in pairs and (longer or len(pair[1]) >= _MIN_DIGITS)
        for pair in pairwise(said)
    )


def _digits_in_order(
    said: Sequence[str], code: Sequence[str], pairs: set[tuple[str, str]]
) -> bool:
    """Whether two neighbouring digit parts of ``code`` are in ``said``
    exactly, one right after the other, as a code's shape: "7 4000" for
    "X7P4000" when its letters were misheard ("act 7 4000"). One number
    alone ("30 units", "2,500 euro") is no code."""
    digits = [p for p in code if _is_digits(p)]
    in_code = set(pairwise(digits))
    return any(pair in in_code and pair in pairs for pair in pairwise(said))


def _core_heard(
    said: Sequence[str], code: Sequence[str], close: set[tuple[str, str]]
) -> bool:
    """Whether ``said`` holds every number of ``code`` (of ``_MIN_DIGITS``
    or more), each exactly and right next to the letter part beside it in the
    code, on the same side ("5.8 MST" for "X-5.8MST-V2", "EVC 7.2" for
    "X1-EVC7.2-PXC"). Callers name a model by that core and leave out the
    brand before it and the version after it, which keeps its score under
    ``MIN_SCORE``. The letter part has two letters or more: one letter is
    mostly a stray word end, which ``_letter_on_number`` reads. ``close``
    (``_close_pairs``) keeps out parts of two sentences ("about EVC. 36
    people"). Letters written between the code's number and another number
    the code does not have there belong to that other number ("at 5 PM 30
    units" is a time, not "PM30")."""
    numbers = [i for i, p in enumerate(code) if _is_digits(p) and len(p) >= _MIN_DIGITS]

    def held(k: int, i: int, j: int) -> bool:
        """``said[k:k + 2]`` is ``code[i]``, ``code[j]`` (j = i + 1), a
        number and its letter part, written close, with no other number on
        the letters' far side."""
        pair = (said[k], said[k + 1])
        if pair != (code[i], code[j]) or pair not in close:
            return False
        if all(_is_digits(p) for p in pair) or not all(
            _is_digits(p) or len(p) >= 2 for p in pair
        ):
            return False
        if _is_digits(pair[0]):
            far, inner, step = k + 2, k + 1, j + 1
        else:
            far, inner, step = k - 1, k, i - 1
        if not 0 <= far < len(said) or not _is_digits(said[far]):
            return True
        touching = (said[far], said[inner]) if far < inner else (said[inner], said[far])
        if touching not in close:
            return True
        return 0 <= step < len(code) and code[step] == said[far]

    def beside(i: int) -> bool:
        sides = [(j, i) for j in (i - 1,) if j >= 0]
        sides += [(i, j) for j in (i + 1,) if j < len(code)]
        return any(held(k, a, b) for a, b in sides for k in range(len(said) - 1))

    return bool(numbers) and all(beside(i) for i in numbers)


def _letters_heard(said: Sequence[str], code: Sequence[str]) -> bool:
    """Whether a letter part of ``code`` is in ``said``, alone or as up to
    ``_JOIN_PARTS`` neighbouring letter parts joined, at ``_LETTER_HEARD``
    or better."""
    letters = [p for p in code if not _is_digits(p)]
    for i in range(len(said)):
        joined = ""
        for piece in said[i : i + _JOIN_PARTS]:
            if piece == _BREAK or _is_digits(piece):
                break
            joined += piece
            if any(_similarity(joined, p) >= _LETTER_HEARD for p in letters):
                return True
    return False


def _windows(
    said: list[str], digits: Sequence[str], numbers: Sequence[str]
) -> list[list[str]]:
    """The distinct stretches of ``said`` around its ``numbers`` near one
    of ``digits`` (a code holding those digits can only sit there), at most
    ``_MAX_WINDOWS``."""
    out: dict[tuple[str, ...], list[str]] = {}
    for i, part in enumerate(said):
        if part in numbers and any(_near(part, d) for d in digits):
            window = said[max(0, i - _CONTEXT_PARTS) : i + _CONTEXT_PARTS + 1]
            out.setdefault(tuple(window), window)
            if len(out) >= _MAX_WINDOWS:
                break
    return list(out.values())


async def load_code_book(db: AsyncSession, organization_id: UUID) -> CodeBook:
    """The workspace's serial IDs that are on at least one of its files."""
    rows = await db.execute(
        select(KnowledgeTagValue.value_key, KnowledgeTagValue.value).where(
            KnowledgeTagValue.organization_id == organization_id,
            KnowledgeTagValue.type == "serial_id",
            exists().where(
                KnowledgeDocumentTag.organization_id == organization_id,
                KnowledgeDocumentTag.type == "serial_id",
                KnowledgeDocumentTag.value_key == KnowledgeTagValue.value_key,
            ),
        )
    )
    return CodeBook((r.value_key, r.value) for r in rows)
