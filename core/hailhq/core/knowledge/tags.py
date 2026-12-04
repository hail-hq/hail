"""Document tags of the knowledge base: the types, their keys and the
checks every written value goes through.

Two types: ``brand`` (the maker) and ``serial_id`` (a model or product
code, like "NX-3600"). A file can hold several values of each type.

``tag_key`` is the one place that says when two spellings are the same
value, for the API route and the automatic tagging step alike:

* brand: case folded, in NFC form. "northgate solar" and "Northgate Solar"
  are one brand.
* serial_id: in NFKC form (full-width "ＮＸ" is "NX"), case folded, with
  every character that is not a letter, a mark or a digit removed: close to the form keyword search uses for codes
  (``text.compact_id``), but marks stay, so two codes one vowel sign apart
  stay two. "NX-3600", "NX 3600" and "nx3600" are one serial ID;
  "NX-3600B" is another.

The display spelling of a value is the first one saved
(``knowledge_tag_values.value``).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from typing import Literal

import regex

__all__ = [
    "MAX_SERIAL_ID_CHARS",
    "MAX_TAG_CHARS",
    "MAX_TAG_VALUES_PER_REQUEST",
    "TagType",
    "check_tag_value",
    "tag_key",
    "unique_tag_values",
]

TagType = Literal["brand", "serial_id"]

# The parts of a serial ID's key: letters with their marks, and digits.
_SERIAL_PART = regex.compile(r"[\p{L}\p{M}\p{N}]+")

# knowledge_tag_values allows 1 to 255 characters for any value.
MAX_TAG_CHARS = 255
# A model or product code is short; a longer value is a sentence.
MAX_SERIAL_ID_CHARS = 64
# A guard on the size of one request (about 1.3 MB of serial IDs), not a
# limit on a file's tags: a person edits a type by sending its whole list,
# so this sits far above any list the automatic step finds in a real file.
MAX_TAG_VALUES_PER_REQUEST = 20_000


def tag_key(tag_type: str, value: str) -> str:
    """The key two spellings of one value share (see the module docstring)."""
    if tag_type == "serial_id":
        return "".join(
            _SERIAL_PART.findall(unicodedata.normalize("NFKC", value).casefold())
        )
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", value).casefold())


def check_tag_value(tag_type: str, value: str) -> str:
    """``value`` with its spaces made single plain spaces, or ValueError with a reason for the customer: it
    must be printable and not blank, at most ``MAX_TAG_CHARS`` characters,
    and a serial ID at most ``MAX_SERIAL_ID_CHARS`` with a letter or a
    digit in it."""
    # A space of any kind (a non-breaking space pasted from a PDF, a tab)
    # counts as a plain space, and a run of spaces as one.
    value = " ".join(value.split())
    if not value or not value.isprintable():
        raise ValueError("tag value must be printable and not blank")
    if tag_type == "serial_id":
        if len(value) > MAX_SERIAL_ID_CHARS:
            raise ValueError(
                f"a serial ID can have at most {MAX_SERIAL_ID_CHARS} characters"
            )
        if not tag_key(tag_type, value):
            raise ValueError("a serial ID needs at least one letter or digit")
    elif len(value) > MAX_TAG_CHARS:
        raise ValueError(f"a tag can have at most {MAX_TAG_CHARS} characters")
    return value


def unique_tag_values(tag_type: str, values: Iterable[str]) -> list[tuple[str, str]]:
    """``(key, value)`` for each value, first spelling of each key only, in
    order. Values must already pass ``check_tag_value``."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for value in values:
        key = tag_key(tag_type, value)
        if key and key not in seen:
            seen.add(key)
            out.append((key, value))
    return out
