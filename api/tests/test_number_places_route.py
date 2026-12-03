"""GET /numbers/places: places with numbers in stock, from what a person typed."""

from unittest.mock import AsyncMock

import pytest
from hailhq.core.schemas import NumberPlace

NEW_YORK = NumberPlace(city="New York", region="NY", label="New York, NY, USA")


@pytest.fixture()
def find(monkeypatch):
    mock = AsyncMock(return_value=[NEW_YORK])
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
        "places": [{"city": "New York", "region": "NY", "label": "New York, NY, USA"}]
    }
    # Upper-case country, trimmed text, a local voice number by default.
    assert find.await_args.args == (org, "US", "nyc", "local", ["voice"])


async def test_places_pass_number_type_and_capabilities(client, org_and_key, find):
    _, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params=[
            ("country_code", "US"),
            ("query", "Austin"),
            ("number_type", "local"),
            ("capabilities", "sms"),
            ("capabilities", "voice"),
        ],
        headers=_auth(key),
    )
    assert resp.status_code == 200, resp.text
    assert find.await_args.args[3:] == ("local", ["sms", "voice"])


@pytest.mark.parametrize(
    "params",
    [
        {"query": "nyc"},
        {"country_code": "US"},
        {"country_code": "USA", "query": "nyc"},
        {"country_code": "1A", "query": "nyc"},
        {"country_code": "US", "query": ""},
        {"country_code": "US", "query": "   "},
        {"country_code": "US", "query": "x" * 65},
        {"country_code": "US", "query": "nyc", "number_type": "landline"},
        {"country_code": "US", "query": "nyc", "capabilities": "fax"},
        # A country Hail does not sell numbers in, like POST /numbers/quotes.
        {"country_code": "ZZ", "query": "nyc"},
    ],
)
async def test_places_reject_bad_input(client, org_and_key, find, params):
    _, _, key = org_and_key
    resp = await client.get("/numbers/places", params=params, headers=_auth(key))
    assert resp.status_code == 422, resp.text
    find.assert_not_awaited()


async def test_places_unsold_country_says_so(client, org_and_key, find):
    _, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params={"country_code": "zz", "query": "nyc"},
        headers=_auth(key),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "we don't offer a local number in ZZ yet"


async def test_places_need_an_api_key(client, find):
    resp = await client.get(
        "/numbers/places", params={"country_code": "US", "query": "nyc"}
    )
    assert resp.status_code == 401


async def test_places_is_not_read_as_a_number_id(client, org_and_key, monkeypatch):
    """End to end through the core module, Google off: "places" is its own
    route, and the text as typed is checked as an exact city name."""
    from hailhq.core import number_places
    from hailhq.core.config import settings

    _, _, key = org_and_key
    monkeypatch.setattr(settings, "google_api_key", "")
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
        "places": [{"city": "London", "region": None, "label": "London"}]
    }
    assert discover.await_args.kwargs["city"] == "London"
    assert discover.await_args.kwargs["region"] is None
