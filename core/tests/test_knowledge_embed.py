"""The hosted embedding client: request shape, normalization, batches,
errors, and the key and width settings. No network: httpx's mock
transport answers."""

from __future__ import annotations

import json

import httpx
import numpy as np
import pytest
from hailhq.core import google_cloud
from hailhq.core.config import settings
from hailhq.core.knowledge import embed
from hailhq.core.knowledge.embed import (
    BATCH,
    DIMS,
    MAX_INPUT_CHARS,
    Embedder,
    EmbeddingConfig,
    EmbeddingUnavailable,
    get_embedder,
    normalize,
)

CONFIG = EmbeddingConfig("https://embed.example.com/v1/", "test-key", "m-1", DIMS)


def answer(texts: list[str], *, scale: float = 3.0, skip_zero_index: bool = True):
    """An OpenAI-style answer, unnormalized, newest index first, with
    ``"index": 0`` left out like Gemini does."""
    data = []
    for i, _ in enumerate(texts):
        row = [0.0] * DIMS
        row[i % DIMS] = scale
        item = {"object": "embedding", "embedding": row}
        if i or not skip_zero_index:
            item["index"] = i
        data.append(item)
    return {"object": "list", "data": list(reversed(data))}


@pytest.fixture()
def requests(monkeypatch):
    """Record requests; reply with ``answer`` unless a test sets ``reply``."""
    seen: list[httpx.Request] = []
    state: dict = {"reply": None}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if state["reply"] is not None:
            return state["reply"](request)
        return httpx.Response(200, json=answer(json.loads(request.content)["input"]))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(embed, "_client", lambda: client)
    return seen, state


def test_normalize_scales_rows_and_refuses_zero() -> None:
    rows = normalize(np.array([[3.0, 4.0], [0.0, 2.0]]))
    assert np.allclose(np.linalg.norm(rows, axis=1), 1)
    assert np.allclose(rows[0], [0.6, 0.8])
    with pytest.raises(EmbeddingUnavailable):
        normalize(np.array([[0.0, 0.0]]))


async def test_request_shape_and_unit_vectors(requests) -> None:
    seen, _ = requests
    vectors = await Embedder(CONFIG).embed(["a", "b", "c"])
    assert vectors.shape == (3, DIMS)
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1)
    # Sorted by index, the missing "index": 0 counting as 0.
    assert [int(np.argmax(v)) for v in vectors] == [0, 1, 2]
    request = seen[0]
    assert str(request.url) == "https://embed.example.com/v1/embeddings"
    assert request.headers["authorization"] == "Bearer test-key"
    assert json.loads(request.content) == {
        "model": "m-1",
        "input": ["a", "b", "c"],
        "dimensions": DIMS,
    }


async def test_batches_and_long_texts_are_cut(requests) -> None:
    seen, _ = requests
    vectors = await Embedder(CONFIG).embed(["x" * 5000] * (BATCH + 1))
    assert vectors.shape == (BATCH + 1, DIMS)
    sizes = [len(json.loads(r.content)["input"]) for r in seen]
    assert sizes == [BATCH, 1]
    assert len(json.loads(seen[0].content)["input"][0]) == MAX_INPUT_CHARS


@pytest.mark.parametrize(
    ("reply", "retry_after"),
    [
        (lambda r: httpx.Response(429, headers={"Retry-After": "7"}), 7.0),
        (
            lambda r: httpx.Response(
                429,
                json=[
                    {
                        "error": {
                            "code": 429,
                            "details": [
                                {
                                    "@type": "type.googleapis.com/google.rpc.QuotaFailure"
                                },
                                {
                                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                                    "retryDelay": "59s",
                                },
                            ],
                        }
                    }
                ],
            ),
            59.0,
        ),
        (
            lambda r: httpx.Response(
                429, json={"error": {"details": [{"retryDelay": "12s"}]}}
            ),
            12.0,
        ),
        (lambda r: httpx.Response(500, json={"error": "x"}), None),
        (lambda r: httpx.Response(200, json={"data": "nope"}), None),
        (lambda r: httpx.Response(200, json=answer(["a", "b"])), None),
    ],
)
async def test_errors_raise_unavailable(requests, reply, retry_after) -> None:
    _, state = requests
    state["reply"] = reply
    with pytest.raises(EmbeddingUnavailable) as caught:
        await Embedder(CONFIG).embed_query("question")
    assert caught.value.retry_after == retry_after
    assert "question" not in str(caught.value)


async def test_timeout_raises_unavailable(requests) -> None:
    _, state = requests

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    state["reply"] = slow
    with pytest.raises(EmbeddingUnavailable, match="ReadTimeout"):
        await Embedder(CONFIG).embed_query("q")


async def test_any_client_error_raises_unavailable(requests) -> None:
    """A bad setting (a URL or key httpx cannot send) fails open too."""
    _, state = requests

    def broken(request):
        raise ValueError("cannot send")

    state["reply"] = broken
    with pytest.raises(EmbeddingUnavailable, match="ValueError"):
        await Embedder(CONFIG).embed_query("q")


async def test_refused_input_is_marked(requests) -> None:
    _, state = requests
    state["reply"] = lambda r: httpx.Response(400, json={"error": "bad"})
    with pytest.raises(EmbeddingUnavailable) as caught:
        await Embedder(CONFIG).embed(["q"])
    assert caught.value.refused
    state["reply"] = lambda r: httpx.Response(429)
    with pytest.raises(EmbeddingUnavailable) as caught:
        await Embedder(CONFIG).embed(["q"])
    assert not caught.value.refused


def test_the_default_is_vertex_on_hails_google_cloud_project(monkeypatch) -> None:
    monkeypatch.setattr(embed, "_warned", set())
    monkeypatch.setattr(settings, "hail_embedding_base_url", "")
    monkeypatch.setattr(settings, "hail_embedding_api_key", "own-key")
    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")
    config = embed.embedding_config()
    # The service account signs it: no key is sent.
    assert (config.base_url, config.api_key) == ("", "")
    monkeypatch.setattr(settings, "google_cloud_project", "")
    assert get_embedder() is None


def test_another_api_needs_its_own_key(monkeypatch) -> None:
    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")
    monkeypatch.setattr(
        settings, "hail_embedding_base_url", "https://api.openai.com/v1"
    )
    monkeypatch.setattr(settings, "hail_embedding_api_key", "")
    assert get_embedder() is None
    monkeypatch.setattr(settings, "hail_embedding_api_key", "own-key")
    assert embed.embedding_config().api_key == "own-key"
    assert get_embedder().model == settings.hail_embedding_model


async def test_vertex_request_shape(monkeypatch) -> None:
    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")
    monkeypatch.setattr(settings, "google_cloud_location", "global")
    monkeypatch.setattr(settings, "google_cloud_embedding_location", "")

    async def signed(url):
        return {"Authorization": "Bearer adc-token"}

    monkeypatch.setattr(google_cloud, "auth_headers", signed)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        count = len(json.loads(request.content)["instances"])
        rows = [[0.0] * DIMS for _ in range(count)]
        for i, row in enumerate(rows):
            row[i] = 2.0
        return httpx.Response(
            200, json={"predictions": [{"embeddings": {"values": r}} for r in rows]}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(embed, "_client", lambda: client)
    config = EmbeddingConfig("", "", "gemini-embedding-001", DIMS)
    vectors = await Embedder(config).embed(["a", "b"])
    assert [int(np.argmax(v)) for v in vectors] == [0, 1]
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1)
    request = seen[0]
    assert str(request.url) == (
        "https://aiplatform.googleapis.com/v1/projects/hail-project/locations/"
        "global/publishers/google/models/gemini-embedding-001:predict"
    )
    # Embeddings take their own location, such as one region near the server.
    monkeypatch.setattr(settings, "google_cloud_embedding_location", "europe-west3")
    await Embedder(config).embed(["a"])
    assert seen[-1].url.host == "europe-west3-aiplatform.googleapis.com"
    assert request.headers["authorization"] == "Bearer adc-token"
    # No task type: the vectors match the ones the Gemini API made.
    assert json.loads(request.content) == {
        "instances": [{"content": "a"}, {"content": "b"}],
        "parameters": {"outputDimensionality": DIMS},
    }


async def test_missing_google_credentials_raise_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")

    async def missing(url):
        raise google_cloud.GoogleCloudUnavailable("no credentials")

    monkeypatch.setattr(google_cloud, "auth_headers", missing)
    config = EmbeddingConfig("", "", "gemini-embedding-001", DIMS)
    with pytest.raises(EmbeddingUnavailable, match="GoogleCloudUnavailable"):
        await Embedder(config).embed_query("q")


def test_other_width_needs_a_migration(monkeypatch, caplog) -> None:
    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")
    monkeypatch.setattr(settings, "hail_embedding_dimensions", 768)
    monkeypatch.setattr(embed, "_warned", set())
    assert get_embedder() is None
    assert "migration" in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "generativelanguage.googleapis.com/v1beta/openai",
        "http://[::1/v1",
        "https://api.example.com:80a/v1",
    ],
)
def test_base_url_must_be_http(monkeypatch, caplog, url) -> None:
    monkeypatch.setattr(settings, "hail_embedding_api_key", "k")
    monkeypatch.setattr(settings, "hail_embedding_base_url", url)
    monkeypatch.setattr(embed, "_warned", set())
    assert get_embedder() is None
    assert "http(s) URL" in caplog.text


async def test_token_refresh_and_request_share_one_deadline(monkeypatch) -> None:
    """A slow token refresh leaves the request only what is left of the
    deadline, so a search on a call never waits twice the timeout."""
    import asyncio

    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")

    async def slow_token(url):
        await asyncio.sleep(0.07)
        return {"Authorization": "Bearer adc-token"}

    class SlowClient:
        async def post(self, *args, **kwargs):
            await asyncio.sleep(0.07)
            raise AssertionError("the deadline should have passed")

    monkeypatch.setattr(google_cloud, "auth_headers", slow_token)
    monkeypatch.setattr(embed, "_client", lambda: SlowClient())
    config = EmbeddingConfig("", "", "gemini-embedding-001", DIMS)
    with pytest.raises(EmbeddingUnavailable, match="TimeoutError"):
        await Embedder(config).embed(["q"], timeout=0.1)
