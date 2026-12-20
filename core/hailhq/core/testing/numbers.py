"""Phone numbers for the rows a test seeds when any number will do."""

from __future__ import annotations

import itertools

# ``phone_numbers`` keeps one live row per number (``phone_numbers_e164_live_uniq``),
# so a random number fails a test now and then when it seeds several rows. A
# counter never repeats in one test run. The tests spell out no fixed number
# that starts with +1 415 7, so a seeded number never equals one of those.
_seeded = itertools.count(1)


def unique_e164() -> str:
    """A US number (+1 415 7xx xxxx) that no earlier call in this run returned."""
    return f"+14157{next(_seeded):06d}"
