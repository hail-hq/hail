"""The names carriers file a city under (carrier_places)."""

from __future__ import annotations

import asyncio
import importlib

import httpx
import pytest
from hailhq.core import carrier_places as stubbed
from hailhq.core.config import settings


@pytest.fixture
def places(monkeypatch):
    """The real module (conftest stubs ``other_names``), with Telnyx set up
    and an empty name store."""
    module = importlib.reload(stubbed)
    monkeypatch.setattr(settings, "telnyx_api_key", "key")
    monkeypatch.setattr(module, "_names", {})
    monkeypatch.setattr(module, "_reading", {})
    return module


def _telnyx(monkeypatch, module, pages, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(dict(request.url.params))
        page = int(request.url.params.get("page[number]", "1"))
        rows = pages[page - 1]
        if isinstance(rows, int):
            return httpx.Response(rows)
        return httpx.Response(
            200,
            json={
                "data": [{"group": g, "count": n} for g, n in rows],
                "meta": {"total_pages": len(pages)},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(module.telnyx, "get_http_client", lambda: client)


async def test_names_that_start_with_the_city_most_numbers_first(monkeypatch, places):
    seen: list[dict] = []
    _telnyx(
        monkeypatch,
        places,
        [
            [("NEW YORK CITY", 10), ("NEW YORK MILLS", 900)],
            [("NEW YORK CITY", 5), ("YONKERS", 50), ("NEW YORKSHIRE", 1)],
        ],
        seen,
    )

    names = await places.other_names("US", "NY", "New York")

    # Only "City" after the name: the same place. "NEW YORK MILLS" is
    # another town, left out whatever its count.
    assert names == ["NEW YORK CITY"]
    assert seen[0]["filter[administrative_area]"] == "NY"
    assert seen[0]["filter[groupBy]"] == "locality"
    assert [s["page[number]"] for s in seen] == ["1", "2"]


async def test_a_carrier_with_the_city_s_own_name_has_no_other(monkeypatch, places):
    """The carrier files Union under "UNION": "UNION CITY" is another town."""
    _telnyx(monkeypatch, places, [[("UNION", 9), ("UNION CITY", 200)]])
    assert await places.other_names("US", "NJ", "Union") == []


async def test_an_own_name_with_no_numbers_does_not_count(monkeypatch, places):
    _telnyx(monkeypatch, places, [[("NEW YORK", 0), ("NEW YORK CITY", 70)]])
    assert await places.other_names("US", "NY", "New York") == ["NEW YORK CITY"]


async def test_a_town_named_with_hyphens_is_not_two_places(monkeypatch, places):
    _telnyx(monkeypatch, places, [[("HASTINGS-ON-HUDSON", 9)]])
    assert await places.other_names("US", "NY", "Hastings") == []


async def test_other_words_after_the_name_are_another_town(monkeypatch, places):
    _telnyx(monkeypatch, places, [[("YORK HAVEN", 9), ("YORKTOWN", 2)]])
    assert await places.other_names("US", "PA", "York") == []


async def test_punctuation_and_accents_do_not_matter(monkeypatch, places):
    """A hyphen joins the city to another place in one rate center name."""
    _telnyx(monkeypatch, places, [[("OTTAWA-HULL", 9), ("MONTREAL ZONE 2", 3)]])
    assert await places.other_names("CA", "ON", "Ottawa") == ["OTTAWA-HULL"]
    assert await places.other_names("CA", "ON", "Montréal") == ["MONTREAL ZONE 2"]


async def test_a_state_is_read_once_a_day(monkeypatch, places):
    seen: list[dict] = []
    _telnyx(monkeypatch, places, [[("NEW YORK CITY", 1)]], seen)
    await places.other_names("US", "NY", "New York")
    await places.other_names("US", "NY", "New York")
    assert len(seen) == 1


async def test_a_failed_read_gives_unknown_names_and_is_tried_again_later(
    monkeypatch, places
):
    """Unknown (None), not "no other names": an empty search is then not
    final. Kept a few minutes, not a day."""
    seen: list[dict] = []
    _telnyx(monkeypatch, places, [500], seen)
    assert await places.other_names("US", "NY", "New York") is None
    assert await places.other_names("US", "NY", "New York") is None
    assert places._names[("US", "NY")][1] is None
    assert len(seen) == 1


async def test_a_slow_read_gives_unknown_names_and_goes_on(monkeypatch, places):
    monkeypatch.setattr(places, "_WAIT_SECONDS", 0.01)
    gate = asyncio.Event()

    async def slow(country, region, client=None):
        await gate.wait()
        return {"NEW YORK CITY": 3}

    monkeypatch.setattr(places.telnyx, "place_names", slow)
    assert await places.other_names("US", "NY", "New York") is None
    gate.set()
    await places._reading[("US", "NY")]
    assert await places.other_names("US", "NY", "New York") == ["NEW YORK CITY"]


@pytest.mark.parametrize(
    ("country", "region", "key"),
    [("US", None, "key"), ("GB", "LN", "key"), ("US", "NY", "")],
)
async def test_no_names_without_a_us_or_canadian_state_or_a_key(
    monkeypatch, places, country, region, key
):
    monkeypatch.setattr(settings, "telnyx_api_key", key)
    seen: list[dict] = []
    _telnyx(monkeypatch, places, [[("NEW YORK CITY", 1)]], seen)
    assert await places.other_names(country, region, "New York") == []
    assert seen == []
