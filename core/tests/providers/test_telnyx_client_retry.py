"""A Telnyx read refused for too many requests is asked once more."""

from __future__ import annotations

import httpx
import pytest
from hailhq.core.providers import telnyx


def _client(answers: list[httpx.Response], seen: list[str]) -> telnyx.TelnyxClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        return answers.pop(0)

    return telnyx.TelnyxClient(
        "key", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(telnyx.asyncio, "sleep", sleep)
    return waits


async def test_read_is_asked_again_after_the_named_wait(no_wait):
    seen: list[str] = []
    client = _client(
        [
            httpx.Response(429, headers={"x-ratelimit-reset": "0.2"}),
            httpx.Response(200, json={"data": []}),
        ],
        seen,
    )
    assert await client.request("GET", "/available_phone_numbers") == {"data": []}
    assert seen == ["GET", "GET"]
    assert no_wait == [0.2]


async def test_wait_is_capped_and_a_second_refusal_raises(no_wait):
    seen: list[str] = []
    client = _client(
        [httpx.Response(429, headers={"retry-after": "30"}), httpx.Response(429)],
        seen,
    )
    with pytest.raises(httpx.HTTPStatusError):
        await client.request("GET", "/available_phone_numbers")
    assert seen == ["GET", "GET"]
    assert no_wait == [telnyx._RATE_LIMIT_WAIT_SECONDS]


async def test_a_change_is_never_asked_again(no_wait):
    seen: list[str] = []
    client = _client([httpx.Response(429)], seen)
    with pytest.raises(httpx.HTTPStatusError):
        await client.request("POST", "/number_orders", json={})
    assert seen == ["POST"]
    assert no_wait == []
