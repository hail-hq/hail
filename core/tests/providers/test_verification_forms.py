"""Checks every carrier plug-in shares."""

import pytest
from hailhq.core.providers.verification.forms import postal_form


@pytest.mark.parametrize(
    "typed,country,written",
    [
        ("11122", "SE", "111 22"),
        ("111 22", "se", "111 22"),
        ("1100053", "PT", "1100-053"),
        ("1100 053", "PT", "1100-053"),
        ("M11AE", "GB", "M1 1AE"),
        ("SW1A1AA", "GB", "SW1A 1AA"),
        ("k1a0b1", "CA", "k1a 0b1"),
        # Not that country's length, or no separator there: as typed.
        ("1112", "SE", "1112"),
        ("SE-111 22", "SE", "SE-111 22"),
        (" 25000 ", "FR", "25000"),
        ("10118-0110", "US", "10118-0110"),
        ("", "SE", ""),
    ],
)
def test_a_postal_code_is_written_as_its_country_writes_it(
    typed, country, written
) -> None:
    assert postal_form(typed, country) == written
