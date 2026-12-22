"""Seeded phone numbers come from a counter, never from random values."""

from __future__ import annotations

import re
from pathlib import Path

from hailhq.core.testing.numbers import unique_e164

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("api", "core", "mcp", "sdk", "voicebot")

# A number field filled from uuid4, random or secrets: two rows of one test can
# get the same number, and ``phone_numbers`` allows one live row per number.
RANDOM_NUMBER = re.compile(
    r"e164\w*\s*=\s*f[\"'][^\"']*\{[^}]*\b(uuid\w*|random|secrets)\b"
)


def test_unique_e164_never_repeats():
    numbers = [unique_e164() for _ in range(1000)]
    assert len(set(numbers)) == len(numbers)
    assert all(re.fullmatch(r"\+14157\d{6}", n) for n in numbers)


def test_no_test_seeds_a_random_phone_number():
    found = [
        f"{path.relative_to(ROOT)}:{n}"
        for package in PACKAGES
        for path in sorted((ROOT / package / "tests").rglob("*.py"))
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if RANDOM_NUMBER.search(line)
    ]
    assert not found, f"use hailhq.core.testing.numbers.unique_e164(): {found}"
