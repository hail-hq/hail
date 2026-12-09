"""The closest product codes to a code speech recognition misheard."""

from __future__ import annotations

import time

from hailhq.core.knowledge.codes import MAX_SUGGESTIONS, CodeBook
from hailhq.core.knowledge.tags import tag_key

# An invented catalogue (no real company or product).
CODES = [
    "NG-K4000-LV",
    "NG-K4000-RX",
    "NG-K8000-LV",
    "NG-M2R4000-LV",
    "NG-M2R4000-TS",
    "NG-M2R8000-TSM",
    "NG-M4T12000-LV",
    "NG-ETH30",
    "NG-WIFI30",
    "NG-BMS",
]


def book(codes: list[str] = CODES) -> CodeBook:
    return CodeBook((tag_key("serial_id", c), c) for c in codes)


def test_a_split_misheard_code_finds_the_closest_first() -> None:
    # "NG K4000 LV" said with a pause: the recognizer wrote "NGT", then
    # "400" (a dropped zero) and "l v" spelled apart.
    said = "NGT\n400, l v, what is the highest voltage it takes?"
    assert book().closest(said)[0] == "NG-K4000-LV"


def test_spelled_parts_and_digits_find_the_code() -> None:
    assert book().closest("the m two r 4000 ts") == ["NG-M2R4000-TS"]
    # The suffix was not said: the code with that number comes first.
    assert book().closest("ng m2r 8000")[0] == "NG-M2R8000-TSM"


def test_a_code_said_in_full_needs_no_suggestion() -> None:
    assert book().closest("Do you have the NG-K4000-LV data sheet?") == []
    assert book().closest("ng k 4000 lv") == []


def test_a_code_said_in_full_leaves_another_misheard_one() -> None:
    # A call turn joins the caller's last sentences: an earlier code said
    # in full must not hide the misheard one after it.
    said = "Do you have the NG-K4000-LV?\nand the m2r 400 ts"
    assert book().closest(said)[0] == "NG-M2R4000-TS"
    assert book().closest("NG-K4000-LV, also NG K 8000?")[0] == "NG-K8000-LV"


def test_counts_prices_and_plain_words_are_no_code() -> None:
    assert book().closest("I need 3 units") == []
    assert book().closest("I need 30 units") == []
    assert book().closest("the price is 400 euro") == []
    assert book().closest("what are your opening hours") == []
    assert book().closest("NGT") == []


def test_at_most_a_few_close_ones() -> None:
    said = book().closest("ng 4000")
    assert 0 < len(said) <= MAX_SUGGESTIONS


def test_an_empty_book_suggests_nothing() -> None:
    assert book([]).closest("ng k 400 lv") == []
    # A code with no digit is never offered.
    assert len(book(["NG-BMS"])) == 0


def test_a_large_catalogue_stays_fast() -> None:
    codes = [
        f"NG-{series}{power}-{kind}"
        for series in ("K", "M2R", "M4T")
        for power in range(1000, 60000, 100)
        for kind in ("LV", "TS")
    ]
    large = book(codes)
    started = time.perf_counter()
    large.closest("NGT\n400, l v, what is the highest voltage it takes?")
    assert time.perf_counter() - started < 2.0


def test_a_long_code_written_without_dashes_still_counts() -> None:
    # Said in full: nothing to suggest.
    assert book().closest("NGM2R4000LV") == []
    # One digit dropped: the closest code is offered.
    assert book().closest("the NGM4T1200LV data sheet") == ["NG-M4T12000-LV"]


def test_a_long_message_full_of_numbers_stays_fast() -> None:
    codes = [f"NG-K{power}-LV" for power in range(1000, 60000, 10)]
    large = book(codes)
    said = " ".join(f"ng {n} lv" for n in range(1000, 1400)) * 3
    started = time.perf_counter()
    large.closest(said)
    assert time.perf_counter() - started < 2.0
