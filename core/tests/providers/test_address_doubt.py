"""A question about an address, for a carrier with no address check."""

import pytest
from hailhq.core.providers.places import google
from hailhq.core.providers.verification import Address
from hailhq.core.providers.verification.address_doubt import address_doubt


def _address(**over) -> Address:
    base = {
        "customer_name": "Sam Lee",
        "street": "12 South Oak Blvd",
        "city": "Springfield",
        "region": "IL",
        "postal_code": "62701",
        "country_code": "US",
    }
    return Address(**{**base, **over})


def _found(monkeypatch, **over) -> None:
    async def lookup(*_):
        return {
            "street": "12 S Oak Boulevard",
            "city": "Springfield",
            "region": "IL",
            "postal_code": "62701",
            **over,
        }

    monkeypatch.setattr(google, "google_address", lookup)


@pytest.mark.parametrize(
    "typed,found,moved",
    [
        ({}, {}, None),
        ({}, {"postal_code": "62701-1234"}, None),
        ({}, {"postal_code": "62704"}, {"postal_code": "62704"}),
        ({"region": "Illinois"}, {}, None),
        ({"region": "TX"}, {}, {"region": "IL"}),
        # A state with an accent or full stops is the same state.
        ({"region": "Québec", "country_code": "CA"}, {"region": "QC"}, None),
        ({"region": "D.C."}, {"region": "DC"}, None),
        # No postal code is asked where the country's mail shows none.
        (
            {"country_code": "PA", "region": "", "postal_code": ""},
            {"region": "Springfield", "postal_code": "0801"},
            None,
        ),
        # A region left empty, where mail shows one: the one found is offered.
        (
            {"country_code": "AU", "region": ""},
            {"region": "VIC"},
            {"region": "VIC"},
        ),
        ({"country_code": "AU", "region": "Victoria"}, {"region": "VIC"}, None),
        ({"country_code": "DE", "region": ""}, {"region": ""}, None),
        # A region typed with the city's name is a region, not an empty one.
        (
            {"country_code": "BR", "city": "São Paulo", "region": "São Paulo"},
            {"city": "São Paulo", "region": "SP"},
            None,
        ),
        # Another street, number or city: nothing sure to say.
        ({}, {"street": "12 Elm Boulevard", "postal_code": "62704"}, None),
        ({}, {"street": "14 S Oak Boulevard", "postal_code": "62704"}, None),
        (
            {"street": "12 Main St"},
            {"street": "12 Martin St", "postal_code": "62704"},
            None,
        ),
        (
            {"street": "12 Main St N"},
            {"street": "12 Main St NE", "postal_code": "62704"},
            None,
        ),
        ({}, {"city": "Shelbyville", "postal_code": "61704"}, None),
        # The city's English name, in the same area.
        (
            {"city": "Neustadt", "country_code": "DE", "region": "Sachsen"},
            {"city": "New Town", "region": "Saxony", "postal_code": "62704"},
            {"postal_code": "62704"},
        ),
    ],
)
async def test_what_is_asked(monkeypatch, typed, found, moved) -> None:
    _found(monkeypatch, **found)
    address = _address(**typed)
    problem = await address_doubt(address)
    if moved is None:
        assert problem is None
        return
    assert problem is not None and problem.field == "address"
    # The street as found, so the customer sees when it is another one.
    assert found.get("street", "12 S Oak Boulevard") in problem.message
    # Only the part in doubt changes.
    assert problem.suggested_address == {
        "street": address.street,
        "city": address.city,
        "region": address.region,
        "postal_code": address.postal_code,
        "country_code": address.country_code,
        **moved,
    }


async def test_no_answer_is_no_question(monkeypatch) -> None:
    async def lookup(*_):
        return None

    monkeypatch.setattr(google, "google_address", lookup)
    assert await address_doubt(_address()) is None


def test_a_blank_region_is_the_city_where_mail_shows_none() -> None:
    assert _address(region=" ", country_code="DE").region == "Springfield"
    assert _address(region="").region == ""
