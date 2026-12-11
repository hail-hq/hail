"""Tag keys and value checks shared by the API route and the tagging step."""

from __future__ import annotations

import pytest
from hailhq.core.knowledge.tags import check_tag_value, tag_key, unique_tag_values


@pytest.mark.parametrize(
    ("tag_type", "a", "b", "same"),
    [
        ("brand", "Northgate Solar", "northgate solar", True),
        ("brand", "Straße", "STRASSE", True),
        ("brand", "Northgate", "Northgate Solar", False),
        ("serial_id", "NX-3600", "nx 3600", True),
        ("serial_id", "NX-3600", "NX.36/00", True),
        ("serial_id", "NX-3600", "NX-3600B", False),
        ("serial_id", "NX-3600", "NX-3601", False),
        ("serial_id", "\u0e01\u0e34-1", "\u0e01-1", False),
        ("serial_id", "\uff2e\uff38-3600", "NX-3600", True),
    ],
)
def test_tag_key_matches_spellings_of_one_value(tag_type, a, b, same) -> None:
    assert (tag_key(tag_type, a) == tag_key(tag_type, b)) is same


def test_brand_key_is_case_folded_nfc() -> None:
    assert tag_key("brand", "ᾈ") == tag_key("brand", "ᾈ")


@pytest.mark.parametrize(
    ("tag_type", "value"),
    [
        ("brand", "   "),
        ("brand", "bad\x00value"),
        ("brand", "a" * 256),
        ("serial_id", "N" * 65),
        ("serial_id", "--/--"),
    ],
)
def test_check_tag_value_refuses_bad_values(tag_type, value) -> None:
    with pytest.raises(ValueError):
        check_tag_value(tag_type, value)


def test_check_tag_value_strips_and_keeps_good_values() -> None:
    assert check_tag_value("brand", "  Northgate Solar ") == "Northgate Solar"
    assert check_tag_value("serial_id", "N" * 64) == "N" * 64
    assert check_tag_value("brand", "a" * 255) == "a" * 255


def test_unique_tag_values_keeps_the_first_spelling_in_order() -> None:
    assert unique_tag_values("serial_id", ["NX-5000", "NX-3600", "nx 3600"]) == [
        ("nx5000", "NX-5000"),
        ("nx3600", "NX-3600"),
    ]


def test_any_kind_of_space_counts_as_a_plain_space() -> None:
    assert check_tag_value("serial_id", "NX 3600") == "NX 3600"
    assert check_tag_value("brand", "Northgate Solar\t") == "Northgate Solar"


def test_a_run_of_spaces_counts_as_one() -> None:
    assert check_tag_value("brand", "Northgate  Solar") == "Northgate Solar"
