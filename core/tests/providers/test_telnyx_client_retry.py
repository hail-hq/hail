"""A Telnyx read that asks for it is asked once more after a short rate
limit wait."""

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


@pytest.mark.parametrize(
    "headers",
    [
        {"x-ratelimit-reset": "0.2"},
        {"retry-after": "0.2"},
        # A wait that is not one is skipped for the next header.
        {"retry-after": "-1", "x-ratelimit-reset": "0.2"},
        {"retry-after": "nan", "x-ratelimit-reset": "0.2"},
    ],
)
async def test_read_is_asked_again_after_the_named_wait(no_wait, headers):
    seen: list[str] = []
    client = _client(
        [httpx.Response(429, headers=headers), httpx.Response(200, json={"data": []})],
        seen,
    )
    answer = await client.request(
        "GET", "/available_phone_numbers", retry_rate_limit=True
    )
    assert answer == {"data": []}
    assert seen == ["GET", "GET"]
    assert no_wait == [0.2]


@pytest.mark.parametrize(
    "headers",
    [
        {"retry-after": "30"},
        # Retry-After comes first: its long wait wins over a short reset.
        {"retry-after": "30", "x-ratelimit-reset": "0.2"},
        {},
    ],
)
async def test_a_long_or_unnamed_wait_is_not_asked_again(no_wait, headers):
    seen: list[str] = []
    client = _client([httpx.Response(429, headers=headers)], seen)
    with pytest.raises(httpx.HTTPStatusError):
        await client.request("GET", "/available_phone_numbers", retry_rate_limit=True)
    assert seen == ["GET"]
    assert no_wait == []


async def test_a_second_refusal_raises(no_wait):
    seen: list[str] = []
    retry = {"retry-after": "0.1"}
    client = _client(
        [httpx.Response(429, headers=retry), httpx.Response(429, headers=retry)], seen
    )
    with pytest.raises(httpx.HTTPStatusError):
        await client.request("GET", "/available_phone_numbers", retry_rate_limit=True)
    assert seen == ["GET", "GET"]


async def test_only_a_read_that_asks_for_it_is_retried(no_wait):
    seen: list[str] = []
    retry = {"retry-after": "0.1"}
    client = _client(
        [httpx.Response(429, headers=retry), httpx.Response(429, headers=retry)], seen
    )
    with pytest.raises(httpx.HTTPStatusError):
        await client.request("GET", "/brands")
    with pytest.raises(httpx.HTTPStatusError):
        await client.request("POST", "/number_orders", json={}, retry_rate_limit=True)
    assert seen == ["GET", "POST"]
    assert no_wait == []
