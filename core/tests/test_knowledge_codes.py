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


def test_a_stray_letter_of_a_plain_word_is_no_family_letter() -> None:
    """The family letter that only the dash sets apart is heard right before
    its number, not when a plain word leaves one behind."""
    codes = book(["NG-S4000", "NG-T30", "NG-M30", "NG-I300", "NG-A4000", "NG-D500"])
    for said in (
        "It's 4000 watts",
        "I don't need 30 units",
        "I'm after 30 units",
        "I need 300",
        "it’s 4000 watts",
        "a 4000 watt unit",
        "a unit of 4000 watts",
        "I'd pay 500 euro",
        "IT'S 4000 WATTS",
        "call at 9 p.m. 30 units is what we need",
    ):
        assert codes.closest(said) == [], said
    assert codes.closest("the S4000 please") == ["NG-S4000"]
    assert codes.closest("It's the A4000") == ["NG-A4000"]
    # Speech recognition often writes the letter and the number apart.
    assert codes.closest("the S 4000 please") == ["NG-S4000"]
    assert codes.closest("It's S 4000") == ["NG-S4000"]
    assert codes.closest("the 'S 4000' please") == ["NG-S4000"]
    # A letter by another number is not that code's letter.
    assert book(["NG-A7P4000"]).closest("I need a 2 pack, 4000 watts") == []
    assert codes.closest("the A3000") == []
    assert book(["NG-M4T12000"]).closest("take the M4, 12 kilometres") == []
    assert book(["NG-PM30"]).closest("at 5 PM 30 units is what we need") == []
    # A longer part is like a plain word too ("don" for "DN").
    assert book(["NG-DN-F100-LV"]).closest("I don't need 100") == []
    # Nor when a code said in full before it wrote that letter and number.
    assert codes.closest("The NG-S4000, it's 4000 watts?") == []
    longer = book(["NG-S4000", "NG-S4000-LV"])
    assert longer.closest("The NG-S4000-LV, it's 4000 watts?") == []


def test_one_number_written_with_a_mark_inside_is_no_pair() -> None:
    """A thousands mark, a decimal mark or a clock time splits one number in
    two parts: they are not two numbers of a code said in order."""
    codes = book(["NG-M2R500-LV", "NG-M12T30"])
    for said in (
        "the price is 2,500 euro",
        "it is 2.500 watts",
        "at 12:30 please",
        "call me at 12.30",
        "on 12/30 please",
        "on 12-30 please",
        "deliver on 2026-12-30",
    ):
        assert codes.closest(said) == [], said
    assert codes.closest("the act 2 500") == ["NG-M2R500-LV"]
    assert codes.closest("the act 2, 500") == ["NG-M2R500-LV"]
    # The mark inside a code's own number still reads as that number.
    assert book().closest("the m2 r 4,000 ts")[0] == "NG-M2R4000-TS"


def test_a_short_form_of_a_code_said_in_full_asks_nothing() -> None:
    """A call turn joins the caller's last sentences: a short form after a
    code said in full mostly means that code, so it is not asked for again.
    Another code heard by its own letters is still offered."""
    codes = book(PREFIXED)
    said = "The QRV-X7P4000-LV. "
    assert codes.closest(said + "What voltage does the X7 4000 take?") == []
    assert codes.closest(said + "The act 7 4000, what voltage?") == []
    assert book(["NG-S4000"]).closest("NGS4000. Is the S4000 in stock?") == []
    other = book([*PREFIXED, "NG-K8000-HV"])
    assert other.closest(said + "And the NG-K8000-HY?") == ["NG-K8000-HV"]


def test_a_code_heard_by_its_own_letters_comes_before_short_forms() -> None:
    """The short forms only fill in when no code was clearly heard: a caller
    who says the part that tells two models apart is not asked for it again,
    and a misheard code is not lost to another one that looks like it."""
    codes = book(PREFIXED)
    for said in ("the X7S 4000", "the X7S4000", "the x7s 4000", "the X7S 4,000"):
        assert codes.closest(said) == ["QRV-X7S4000-LV"], said
    for said in ("the S version of the X7 4000", "the X7 4000 with the S"):
        assert codes.closest(said) == ["QRV-X7S4000-LV"], said
    assert codes.closest("the X7 4000 TP") == ["QRV-X7P4000-TP"]
    assert codes.closest("the X7S 4000 TP")[0] == "QRV-X7P4000-TP"
    assert book().closest("NGT 4000 RX. And the K8000?") == ["NG-K4000-RX"]
    digits = book(["NG-K4000-LV", "4000123"])
    assert digits.closest("part 4000124 for the K4000") == ["4000123"]
    zero = book(["NG-K4000-LV", "NG-K400-TS"])
    assert zero.closest("the K400 LV")[0] == "NG-K4000-LV"


def test_a_family_letter_said_leaves_out_other_families() -> None:
    codes = book([*PREFIXED, "QRV-K7M4000"])
    assert set(codes.closest("the X7 4000")) == set(PREFIXED[:3])


# Invented models whose names hold a decimal number, as capacities and
# powers often do.
DECIMAL = [
    "QRV-B-5.8MST-V2",
    "QRV-B-5.8SLV-V2",
    "QRV-J-4.8LT",
    "QRV-W-7.2-PXC",
    "QRV-W1-EVC3.6-PLC",
]


def test_a_decimal_number_said_in_a_code_finds_it() -> None:
    """A code's key drops its marks ("5.8" keys as "58"), and speech
    recognition writes the number with its mark: "5.8" and "5,8" are that
    one number, not two single digits."""
    codes = book(DECIMAL)
    for said in (
        "the battery 5.8 MST does not charge, how long is its warranty?",
        "the 5,8 MST battery",
        "my 5.8MST",
    ):
        assert codes.closest(said)[0] == "QRV-B-5.8MST-V2", said
    assert codes.closest("the 7.2 PXC wallbox")[0] == "QRV-W-7.2-PXC"
    # The letters before the number, the brand and the suffix left out.
    assert codes.closest("how many kW has the EVC 3.6?") == ["QRV-W1-EVC3.6-PLC"]
    assert codes.named("is the QRV-B-5.8MST-V2 in stock?") == ["QRV-B-5.8MST-V2"]
    assert codes.closest("is the QRV-B-5.8MST-V2 in stock?") == []
    # A code said in full, then another by its core alone.
    assert codes.closest("I have the QRV-B-5.8MST-V2 and the EVC 3.6") == [
        "QRV-W1-EVC3.6-PLC"
    ]


def test_a_decimal_measure_alone_is_no_code() -> None:
    codes = book(DECIMAL)
    assert codes.closest("it holds 5.8 kWh") == []
    assert codes.closest("the price is 7.20 euro") == []
    # The letters end one sentence, the number starts the next.
    assert codes.closest("We spoke about EVC. 36 people agreed") == []
    assert codes.closest("Is it the MST? 5.8 kWh, I think") == []


def test_a_dash_or_slash_between_numbers_still_parts_them() -> None:
    """Only a decimal or thousands mark joins two numbers: "X7-4000" is
    the family and the number said apart, not the number "74000"."""
    assert set(book(PREFIXED).closest("I have X7-4000.")) == set(PREFIXED[:3])
    assert set(book(PREFIXED).closest("X7/4000 please")) == set(PREFIXED[:3])
    assert book().closest("the M4-12000")[0] == "NG-M4T12000-LV"


def test_a_period_that_parts_two_numbers_of_a_code_still_parts_them() -> None:
    """A period in a code's spelling may part two numbers ("X7.4000"), not
    mark a decimal: the code said apart ("X7 4000") still finds it."""
    codes = book(["QRV-X7.4000", "QRV-X7.5000"])
    assert codes.closest("the X7 4000") == ["QRV-X7.4000"]


def test_four_digits_after_a_period_or_comma_are_a_number_of_their_own() -> None:
    """A decimal or thousands mark has three digits at most after it: "X7.4000"
    is the family and the number, "4000,5000" two numbers."""
    for said in ("I have X7.4000", "the X7 4000,5000"):
        assert set(book(PREFIXED).closest(said)) == set(PREFIXED[:3]), said
    assert book().closest("the M4.12000")[0] == "NG-M4T12000-LV"
