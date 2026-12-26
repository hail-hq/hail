"""``client.calls.list_suppressions`` / ``client.calls.delete_suppression``."""

from __future__ import annotations

import httpx
import respx
from hail import Client

from tests.conftest import make_suppression_response


def _call_suppression() -> dict:
    return make_suppression_response(
        recipient="+15555550142",
        channel="voice",
        reason="the person asked on a call not to be called again",
        source="call_request",
    )


@respx.mock
async def test_calls_list_suppressions(base_url: str, api_key: str) -> None:
    payload = {"items": [_call_suppression()], "next_cursor": None}
    route = respx.get(f"{base_url}/calls/suppressions").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        result = await c.calls.list_suppressions(cursor="c1", limit=10)
    assert result.items[0].source == "call_request"
    assert dict(route.calls.last.request.url.params) == {"cursor": "c1", "limit": "10"}


@respx.mock
async def test_calls_delete_suppression(base_url: str, api_key: str) -> None:
    route = respx.delete(f"{base_url}/calls/suppressions/+15555550142").mock(
        return_value=httpx.Response(204)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        assert await c.calls.delete_suppression("+15555550142") is None
    assert route.called
