"""A second look at an address, for a carrier with no address check of its
own. A question to the customer, never a refusal: they can keep theirs."""

from __future__ import annotations

from hailhq.core.providers.places import google
from hailhq.core.providers.verification.base import Address, Problem
from hailhq.core.providers.verification.forms import (
    address_words,
    near_code,
    number_words,
    plain_code,
)
from hailhq.core.regions import REGIONS
from hailhq.core.schemas import NO_POSTAL_CODES

__all__ = ["address_doubt"]


def _same_word(a: str, b: str) -> bool:
    """The same word, or one short for the other: its first letters, three at
    most ("Ave" and "Avenue"), or its letters in order with no vowel ("Blvd"
    and "Boulevard"). "Main" is not short for "Martin". Two words of one or
    two letters are both short already: "N" is not "NE"."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if len(long) <= 2:
        return False
    if len(short) <= 3 and long.startswith(short):
        return True
    rest = iter(long)
    return (
        short[0] == long[0]
        and not set(short) & set("aeiou")
        and all(c in rest for c in short)
    )


def _same_street(typed: str, found: str) -> bool:
    """The same numbers and the same street name, in any short form. "2 Main
    St" is "Main Street 2"."""
    if number_words(typed) != number_words(found):
        return False
    a, b = (
        [w for w in address_words(s) if not number_words(w)] for s in (typed, found)
    )
    return len(a) == len(b) and all(map(_same_word, a, b))


def _state(country: str, value: str) -> str | None:
    """The state code of a US or Canadian region ("Texas" is "TX"), without
    accents and punctuation ("Québec", "D.C.")."""
    text = plain_code(value)
    for code, name in REGIONS.get(country, {}).items():
        if text in (plain_code(code), plain_code(name)):
            return code
    return None


async def address_doubt(address: Address) -> Problem | None:
    """A postal code or state that does not go with the typed street and
    city, and the address as found, to offer. None when it goes together,
    or when nothing sure is found."""
    country = address.country_code.strip().upper()
    found = await google.google_address(
        address.street, address.city, address.postal_code, country
    )
    if found is None or not _same_street(address.street, found["street"]):
        return None
    here, there = set(address_words(address.city)), set(address_words(found["city"]))
    one_city = bool(here and there) and (here <= there or there <= here)
    near = near_code(address.postal_code, found["postal_code"])
    # The city can come with its English name: a near code then says it is
    # the same place.
    if not one_city and not near:
        return None
    moved: dict[str, str] = {}
    typed_code, code = plain_code(address.postal_code), plain_code(found["postal_code"])
    # "12345" is the short form of "12345-6789". A country whose mail shows no
    # code has none to correct.
    if country not in NO_POSTAL_CODES and (
        not typed_code
        or not (typed_code.startswith(code) or code.startswith(typed_code))
    ):
        moved["postal_code"] = found["postal_code"]
    state = _state(country, found["region"])
    if state and state != _state(country, address.region):
        moved["region"] = state
    # A region left empty holds the city (``Address``). Google names one only
    # where mail shows it.
    elif country not in REGIONS and (
        plain_code(address.region) == plain_code(address.city)
        and plain_code(found["region"])
        not in ("", plain_code(address.city), plain_code(found["city"]))
    ):
        moved["region"] = found["region"]
    if not moved:
        return None
    what = " and ".join(
        {"postal_code": "postal code", "region": "state or province"}[k] for k in moved
    )
    values = " ".join(moved[k] for k in ("region", "postal_code") if k in moved)
    return Problem(
        field="address",
        message=(
            f"Check the {what}. We found {found['street']} in "
            f"{address.city.strip()} with {values}."
        ),
        suggested_address={
            "street": address.street.strip(),
            "city": address.city.strip(),
            "region": moved.get("region", address.region.strip()),
            "postal_code": moved.get("postal_code", address.postal_code.strip()),
            "country_code": country,
        },
    )
