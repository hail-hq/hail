"""The names carriers file a city under (carrier_places)."""

from __future__ import annotations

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
    monkeypatch.setattr(module, "get_http_client", lambda: client)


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


async def test_the_exact_name_is_not_another_name(monkeypatch, places):
    _telnyx(monkeypatch, places, [[("AUSTIN", 9), ("AUSTIN NORTH", 2)]])
    assert await places.other_names("US", "TX", "austin") == ["AUSTIN NORTH"]


async def test_punctuation_and_accents_do_not_matter(monkeypatch, places):
    _telnyx(monkeypatch, places, [[("OTTAWA-HULL", 9), ("MONTREAL ZONE 2", 3)]])
    assert await places.other_names("CA", "ON", "Ottawa") == ["OTTAWA-HULL"]
    assert await places.other_names("CA", "ON", "Montréal") == ["MONTREAL ZONE 2"]


async def test_a_state_is_read_once_a_day(monkeypatch, places):
    seen: list[dict] = []
    _telnyx(monkeypatch, places, [[("NEW YORK CITY", 1)]], seen)
    await places.other_names("US", "NY", "New York")
    await places.other_names("US", "NY", "New York")
    assert len(seen) == 1


async def test_a_failed_read_gives_no_names_and_is_tried_again_later(
    monkeypatch, places
):
    seen: list[dict] = []
    _telnyx(monkeypatch, places, [500], seen)
    assert await places.other_names("US", "NY", "New York") == []
    assert await places.other_names("US", "NY", "New York") == []
    # Kept a few minutes, not a day.
    assert places._names[("US", "NY")][1] == {}
    assert len(seen) == 1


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
