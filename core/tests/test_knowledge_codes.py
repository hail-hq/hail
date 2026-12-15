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


def test_a_full_code_leaves_the_same_number_in_another_code() -> None:
    # Only the words that spelled the full code are set aside: the same
    # number in the misheard code after it still counts.
    said = "NG-K4000-LV and the m2 r 4000 tx"
    assert book().closest(said)[0] == "NG-M2R4000-TS"
    # A full code with its number said in two parts still frees the rest.
    said = "ng k 40 00 lv and the m2r 400 ts"
    assert book().closest(said)[0] == "NG-M2R4000-TS"


def test_a_code_of_digits_only_is_offered_when_one_digit_is_wrong() -> None:
    digits = book([*CODES, "4711-2030", "100234", "4711"])
    assert digits.closest("article 10234 please") == ["100234"]
    assert digits.closest("is 4711 2031 in stock") == ["4711-2030"]
    # Said in full, or two digits wrong: nothing to offer.
    assert digits.closest("is 4711 2030 in stock") == []
    assert digits.closest("article 109934") == []
    # Too short to be told from a price or a count.
    assert len(book(["4711"])) == 0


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


def test_named_lists_the_codes_said_in_full_last_first() -> None:
    # A caller who corrects a code means the one they said last.
    assert book().named("NG-K8000-LV, sorry, the ng k 4000 lv?") == [
        "NG-K4000-LV",
        "NG-K8000-LV",
    ]
    # Misheard or partial: named in full by nobody.
    assert book().named("ng k 400 lv") == []
    assert book().named("what are your opening hours") == []


def test_a_family_code_inside_a_model_code_is_not_named() -> None:
    codes = [*CODES, "NG-K8000"]
    assert book(codes).named("NG-K8000-LV rated current") == ["NG-K8000-LV"]
    # Said on its own, it is named.
    assert book(codes).named("NG-K8000 or NG-K4000-LV") == [
        "NG-K4000-LV",
        "NG-K8000",
    ]


def test_a_code_said_again_inside_a_longer_one_keeps_its_own_place() -> None:
    """The family code was said on its own first; its copy inside the
    model code said last does not move it: the model code comes first."""
    codes = ["NG-K8000", "NG-K4000-LV", "NG-K8000-LV"]
    assert book(codes).named("NG-K8000, or NG-K4000-LV, no, NG-K8000-LV") == [
        "NG-K8000-LV",
        "NG-K4000-LV",
        "NG-K8000",
    ]


# A brand prefix written apart from the family letter: without its dash the
# key fuses them ("qrv" + "x7p4000lv" reads "qrvx7p4000lv").
PREFIXED = ["QRV-X7P4000-LV", "QRV-X7P4000-TP", "QRV-X7S4000-LV", "QRV-X7P6000-LV"]


def test_a_family_said_without_its_brand_finds_every_model_of_it() -> None:
    """The caller says the family and the number, not the brand: every
    model of that family and number is offered, whatever other letters the
    sentence holds (the "s" of "It's" is no model's letter)."""
    for said in (
        "I have X7 4000.",
        "It's the X7 4000",
        "the x 7 4000 one",
        # The family letter misheard as a word: its digits keep their order.
        "It's the act 7 4000, I think.",
    ):
        assert set(book(PREFIXED).closest(said)) == {
            "QRV-X7P4000-LV",
            "QRV-X7P4000-TP",
            "QRV-X7S4000-LV",
        }, said


def test_a_prefixed_code_said_in_full_is_named() -> None:
    assert book(PREFIXED).named("it's the QRV X7P4000 LV") == ["QRV-X7P4000-LV"]
    assert book(PREFIXED).closest("the X7P 4000 LV")[0] == "QRV-X7P4000-LV"
