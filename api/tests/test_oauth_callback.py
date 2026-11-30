"""The sign-in return address forwards the provider's answer unchanged."""

from __future__ import annotations

import httpx
import pytest
from hailhq.api.main import app
from hailhq.api.ratelimit import _EXEMPT_PATHS
from hailhq.core.config import settings


@pytest.fixture
def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def test_the_callback_forwards_the_query_with_a_308(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "nango_base_url", "https://api.nango.dev")
    resp = await client.get("/oauth/callback?code=abc%2F1&state=xyz")
    assert resp.status_code == 308
    assert (
        resp.headers["location"]
        == "https://api.nango.dev/oauth/callback?code=abc%2F1&state=xyz"
    )


async def test_the_callback_follows_a_self_hosted_sign_in_service(
    client, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "nango_base_url", "https://nango.example.com/")
    resp = await client.get("/oauth/callback?error=access_denied")
    assert resp.headers["location"] == (
        "https://nango.example.com/oauth/callback?error=access_denied"
    )


async def test_the_callback_is_not_in_the_public_api(client) -> None:
    assert "/oauth/callback" not in app.openapi()["paths"]


async def test_the_callback_carries_no_deprecation_or_rate_limit(client) -> None:
    resp = await client.get("/oauth/callback?code=abc&state=xyz")
    assert "deprecation" not in resp.headers and "link" not in resp.headers
    assert "/oauth/callback" in _EXEMPT_PATHS


async def test_a_form_post_return_is_forwarded_too(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "nango_base_url", "https://api.nango.dev")
    resp = await client.post("/oauth/callback", data={"code": "abc"})
    assert resp.status_code == 308
    assert resp.headers["location"] == "https://api.nango.dev/oauth/callback"
