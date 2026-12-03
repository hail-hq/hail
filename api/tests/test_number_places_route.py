"""GET /numbers/places: places with local numbers in stock, from typed text."""

from unittest.mock import AsyncMock

import pytest
from hailhq.core import number_places
from hailhq.core.config import settings
from hailhq.core.number_places import PlaceSearch
from hailhq.core.providers.places import google
from hailhq.core.schemas import NumberPlace

NEW_YORK = NumberPlace(city="New York", region="NY", label="New York, NY, USA")


@pytest.fixture()
def find(monkeypatch):
    mock = AsyncMock(return_value=PlaceSearch([NEW_YORK], False))
    monkeypatch.setattr("hailhq.core.number_places.find_number_places", mock)
    return mock


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_places_returns_places_with_stock(client, org_and_key, find):
    org, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params={"country_code": "us", "query": "  nyc "},
        headers=_auth(key),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "places": [{"city": "New York", "region": "NY", "label": "New York, NY, USA"}],
        "incomplete": False,
    }
    # Upper-case country, trimmed text, a voice number by default.
    assert find.await_args.args == (org, "US", "nyc", ["voice"])


async def test_places_say_when_a_carrier_did_not_answer(client, org_and_key, find):
    _, _, key = org_and_key
    find.return_value = PlaceSearch([], True)
    resp = await client.get(
        "/numbers/places",
        params={"country_code": "US", "query": "nyc"},
        headers=_auth(key),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"places": [], "incomplete": True}


async def test_places_drop_repeated_capabilities_before_the_limit(
    client, org_and_key, find
):
    _, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params=[
            ("country_code", "US"),
            ("query", "Austin"),
            ("capabilities", "voice"),
            ("capabilities", "voice"),
            ("capabilities", "sms"),
        ],
        headers=_auth(key),
    )
    assert resp.status_code == 200, resp.text
    assert find.await_args.args[3] == ["voice", "sms"]


@pytest.mark.parametrize(
    "params",
    [
        {"query": "nyc"},
        {"country_code": "US"},
        {"country_code": "USA", "query": "nyc"},
        {"country_code": "1A", "query": "nyc"},
        {"country_code": "US", "query": ""},
        {"country_code": "US", "query": "n"},
        {"country_code": "US", "query": " n "},
        {"country_code": "US", "query": "   "},
        {"country_code": "US", "query": "x" * 65},
        {"country_code": "US", "query": "nyc", "capabilities": "fax"},
        [
            ("country_code", "US"),
            ("query", "nyc"),
            ("capabilities", "voice"),
            ("capabilities", "sms"),
            ("capabilities", "fax"),
        ],
        # A country Hail does not sell local numbers in, like POST /numbers/quotes.
        {"country_code": "ZZ", "query": "nyc"},
    ],
)
async def test_places_reject_bad_input(client, org_and_key, find, params):
    _, _, key = org_and_key
    resp = await client.get("/numbers/places", params=params, headers=_auth(key))
    assert resp.status_code == 422, resp.text
    find.assert_not_awaited()


async def test_places_short_query_says_so(client, org_and_key, find):
    _, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params={"country_code": "US", "query": " n "},
        headers=_auth(key),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "query must have at least 2 characters"


async def test_places_unsold_country_says_so(client, org_and_key, find):
    _, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params={"country_code": "zz", "query": "nyc"},
        headers=_auth(key),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "we don't offer local numbers in ZZ yet"


async def test_places_need_an_api_key(client, find):
    resp = await client.get(
        "/numbers/places", params={"country_code": "US", "query": "nyc"}
    )
    assert resp.status_code == 401


async def test_places_is_not_read_as_a_number_id(client, org_and_key, monkeypatch):
    """End to end through the core module, Google off: "places" is its own
    route, and the text as typed is checked as an exact city name."""
    _, _, key = org_and_key
    monkeypatch.setattr(settings, "google_api_key", "")
    monkeypatch.setattr(google, "_warned_no_key", True)
    monkeypatch.setattr(number_places, "_stock_cache", {})
    discover = AsyncMock(return_value=([object()], []))
    monkeypatch.setattr(number_places, "discover_offers", discover)

    resp = await client.get(
        "/numbers/places",
        params={"country_code": "GB", "query": "London"},
        headers=_auth(key),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "places": [{"city": "London", "region": None, "label": "London"}],
        "incomplete": False,
    }
    assert discover.await_args.args[2] == "local"
    assert discover.await_args.kwargs["city"] == "London"
    assert discover.await_args.kwargs["region"] is None
