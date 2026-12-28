"""GET /numbers/places: places with local numbers in stock, from typed text."""

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.api.main import app
from hailhq.api.routes import numbers as numbers_routes
from hailhq.core import number_places
from hailhq.core.config import settings
from hailhq.core.models import ApiKey
from hailhq.core.number_places import PlaceSearch, _TtlCache
from hailhq.core.providers.places import google
from hailhq.core.schemas import NumberPlace

from tests.conftest import insert_org_and_key, mint_test_key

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
    # Upper-case country, trimmed text, voice and SMS by default (as
    # quote_numbers asks).
    assert find.await_args.args == (org, "US", "nyc", ["voice", "sms"])


@pytest.mark.parametrize(("sent", "stock"), [({}, True), ({"stock": "false"}, False)])
async def test_places_check_stock_unless_told_not_to(
    client, org_and_key, find, sent, stock
):
    _, _, key = org_and_key
    resp = await client.get(
        "/numbers/places",
        params={"country_code": "US", "query": "Austin", **sent},
        headers=_auth(key),
    )
    assert resp.status_code == 200, resp.text
    assert find.await_args.kwargs == {"stock": stock}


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
    monkeypatch.setattr(settings, "google_cloud_project", "")
    monkeypatch.setattr(google, "_warned_no_project", True)
    monkeypatch.setattr(number_places, "_stock_cache", _TtlCache(10, 600))
    monkeypatch.setattr(number_places, "_google_cache", _TtlCache(10, 600))
    monkeypatch.setattr(number_places, "_city_cache", _TtlCache(10, 600))
    monkeypatch.setattr(number_places, "_no_city_cache", _TtlCache(10, 60))
    discover = AsyncMock(return_value=([None], []))
    monkeypatch.setattr(number_places, "discover_stock", discover)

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
    assert discover.await_args.args[1] == "local"
    assert discover.await_args.kwargs["city"] == "London"
    assert discover.await_args.kwargs["region"] is None


async def test_places_limit_is_per_workspace(
    client, async_session, org_and_key, find, monkeypatch
):
    """Every key of one workspace shares one bucket; another workspace has
    its own."""
    monkeypatch.setattr(numbers_routes, "_PLACES_PER_MINUTE", 3)
    _, first_key, first = org_and_key
    now = datetime.now(timezone.utc)
    second, hashed = mint_test_key()
    async_session.add(
        ApiKey(
            id=uuid.uuid4(),
            name="second-key",
            start=second[:14],
            reference_id=first_key.reference_id,
            prefix="hl_live_",
            key=hashed,
            created_at=now,
            updated_at=now,
        )
    )
    await async_session.commit()
    params = {"country_code": "US", "query": "nyc"}

    for key in (first, second, first):
        ok = await client.get("/numbers/places", params=params, headers=_auth(key))
        assert ok.status_code == 200, ok.text
    limited = await client.get("/numbers/places", params=params, headers=_auth(second))

    assert limited.status_code == 429
    assert limited.json()["detail"] == (
        "Too many place searches. Wait a moment, then try again."
    )
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.headers["RateLimit-Limit"] == "3"
    assert find.await_count == 3

    other_org = await insert_org_and_key(
        async_session, org_name="Northgate", org_slug="northgate"
    )
    other = await client.get(
        "/numbers/places", params=params, headers=_auth(other_org[2])
    )
    assert other.status_code == 200, other.text


def test_places_docs_name_no_limit():
    """Customer copy never states the limit: the spec says what to do."""
    op = app.openapi()["paths"]["/v1/numbers/places"]["get"]
    limited = op["responses"]["429"]["description"]
    assert limited.startswith("Too many place searches. Wait a moment, then try again.")
    assert str(numbers_routes._PLACES_PER_MINUTE) not in op["description"] + limited
    assert "Retry-After" in op["responses"]["429"]["headers"]


async def test_places_limit_counts_only_searches_that_run(
    client, org_and_key, find, monkeypatch
):
    monkeypatch.setattr(numbers_routes, "_PLACES_PER_MINUTE", 1)
    _, _, key = org_and_key
    for refused in (
        {"country_code": "US", "query": " n "},
        {"country_code": "ZZ", "query": "nyc"},
    ):
        resp = await client.get("/numbers/places", params=refused, headers=_auth(key))
        assert resp.status_code == 422, resp.text
    ok = await client.get(
        "/numbers/places",
        params={"country_code": "US", "query": "nyc"},
        headers=_auth(key),
    )
    assert ok.status_code == 200, ok.text
    limited = await client.get(
        "/numbers/places",
        params={"country_code": "US", "query": "nyc"},
        headers=_auth(key),
    )
    assert limited.status_code == 429
