"""The re-ranker orders a search's hits, and keeps the search's order when it
is not set up, fails or is slow."""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
from hailhq.core.config import settings
from hailhq.core.knowledge import rerank
from hailhq.core.knowledge.index import Hit, Piece

URL = "https://api.cohere.com/v2/rerank"


def _hits(*texts: str) -> list[Hit]:
    return [
        Hit(
            Piece(
                id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                document_name=f"Warranty {i}.md",
                text=t,
            ),
            1.0 / (i + 1),
        )
        for i, t in enumerate(texts)
    ]


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(settings, "cohere_api_key", "test-key")
    monkeypatch.setattr(settings, "hail_rerank_model", "rerank-test")


async def test_the_re_ranker_orders_the_hits(key, respx_mock) -> None:
    hits = _hits("parts list", "ten years warranty", "wall bracket")
    route = respx_mock.post(URL).respond(
        200, json={"results": [{"index": 1}, {"index": 0}, {"index": 2}]}
    )
    out = await rerank.reranked("how long is the warranty?", hits, 2)
    assert out == [hits[1], hits[0]]
    body = json.loads(route.calls.last.request.content)
    assert body["model"] == "rerank-test" and body["top_n"] == 2
    # The file name goes with each passage.
    assert body["documents"][1] == "Warranty 1.md\nten years warranty"
    assert route.calls.last.request.headers["Authorization"] == "Bearer test-key"


async def test_no_key_keeps_the_search_order(monkeypatch, respx_mock) -> None:
    monkeypatch.setattr(settings, "cohere_api_key", "")
    hits = _hits("a", "b", "c")
    assert await rerank.reranked("q", hits, 2) == hits[:2]
    assert not respx_mock.calls


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(429),
        httpx.Response(200, json={"unexpected": True}),
        httpx.ConnectError("down"),
    ],
)
async def test_a_failure_keeps_the_search_order(key, respx_mock, answer) -> None:
    hits = _hits("a", "b", "c")
    route = respx_mock.post(URL)
    if isinstance(answer, Exception):
        route.side_effect = answer
    else:
        route.return_value = answer
    assert await rerank.reranked("q", hits, 2) == hits[:2]


async def test_a_slow_answer_keeps_the_search_order(key, respx_mock) -> None:
    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"results": [{"index": 2}]})

    respx_mock.post(URL).side_effect = slow
    hits = _hits("a", "b", "c")
    assert await rerank.reranked("q", hits, 2, timeout=0.05) == hits[:2]


async def test_indexes_out_of_range_or_repeated_are_dropped(key, respx_mock) -> None:
    respx_mock.post(URL).respond(
        200, json={"results": [{"index": 2}, {"index": 2}, {"index": 9}]}
    )
    hits = _hits("a", "b", "c")
    assert await rerank.reranked("q", hits, 2) == [hits[2]]


async def test_warm_opens_the_connection_and_never_raises(key, respx_mock) -> None:
    route = respx_mock.post("https://api.cohere.com/v1/check-api-key")
    route.side_effect = httpx.ConnectError("down")
    await rerank.warm()
    route.side_effect = None
    route.return_value = httpx.Response(200, json={"valid": True})
    await rerank.warm()
    assert route.call_count == 2


async def test_warm_without_a_key_sends_nothing(monkeypatch, respx_mock) -> None:
    monkeypatch.setattr(settings, "cohere_api_key", "")
    await rerank.warm()
    assert not respx_mock.calls


async def test_a_slow_answer_opens_a_new_connection(key, respx_mock) -> None:
    """A timeout drops the connection: the next turn must not start cold."""

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"results": []})

    respx_mock.post(URL).side_effect = slow
    check = respx_mock.post("https://api.cohere.com/v1/check-api-key").respond(200)
    await rerank.reranked("q", _hits("a", "b"), 2, timeout=0.05)
    await asyncio.wait_for(rerank._rewarming[asyncio.get_running_loop()], 1)
    assert check.called
