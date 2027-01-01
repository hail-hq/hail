"""``get_call_settings`` and ``update_call_settings``: the workspace call
settings through MCP, sent to ``/v1/call-settings``."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from hailhq.mcp import tools
from hailhq.mcp.hail_client import HailClient

_BASE_URL = "http://hail-test"
_SETTINGS = {
    "follow_caller_language": False,
    "recording_enabled": True,
    "recording_available": True,
    "recording_retention_days": 30,
    "transcript_retention_days": None,
    "max_duration_seconds": 900,
    "default_max_duration_seconds": 300,
    "ai_disclosure_line": None,
}


@pytest.fixture()
async def client():
    c = HailClient(base_url=_BASE_URL, api_key="test-key")
    yield c
    await c.aclose()


@respx.mock
async def test_get_reads_the_settings(client) -> None:
    respx.get(f"{_BASE_URL}/call-settings").mock(
        return_value=httpx.Response(200, json=_SETTINGS)
    )
    got = await tools.get_call_settings(client=client)
    assert got["max_duration_seconds"] == 900
    assert got["follow_caller_language"] is False


@pytest.mark.parametrize(
    ("args", "body"),
    [
        ({"follow_caller_language": True}, {"follow_caller_language": True}),
        ({"follow_caller_language": False}, {"follow_caller_language": False}),
        (
            {"recording_enabled": True, "recording_retention_days": 7},
            {"recording_enabled": True, "recording_retention_days": 7},
        ),
        ({"transcript_retention_days": 0}, {"transcript_retention_days": 0}),
        ({"transcript_retention_days": 30}, {"transcript_retention_days": 30}),
        (
            {"clear_fields": ["transcript_retention_days"]},
            {"transcript_retention_days": None},
        ),
        ({"clear_fields": ["max_duration_seconds"]}, {"max_duration_seconds": None}),
        (
            {"ai_disclosure_line": None, "clear_fields": ["ai_disclosure_line"]},
            {"ai_disclosure_line": None},
        ),
    ],
)
@respx.mock
async def test_update_sends_only_what_was_given(client, args, body) -> None:
    route = respx.patch(f"{_BASE_URL}/call-settings").mock(
        return_value=httpx.Response(200, json=_SETTINGS)
    )
    got = await tools.update_call_settings(client=client, **args)
    assert "error" not in got, got
    assert json.loads(route.calls.last.request.content) == body


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({}, "nothing to change"),
        ({"clear_fields": ["recording_enabled"]}, "cannot clear recording_enabled"),
        (
            {"max_duration_seconds": 600, "clear_fields": ["max_duration_seconds"]},
            "cannot both set and clear",
        ),
        ({"max_duration_seconds": 30}, "max_duration_seconds"),
        (
            {
                "transcript_retention_days": 7,
                "clear_fields": ["transcript_retention_days"],
            },
            "cannot both set and clear",
        ),
    ],
)
@respx.mock
async def test_update_refuses_bad_input_before_any_request(client, args, error) -> None:
    route = respx.patch(f"{_BASE_URL}/call-settings")
    got = await tools.update_call_settings(client=client, **args)
    assert error in got["error"], got
    assert not route.called


@respx.mock
async def test_update_passes_the_api_refusal_on(client) -> None:
    respx.patch(f"{_BASE_URL}/call-settings").mock(
        return_value=httpx.Response(
            403,
            json={
                "detail": "Only workspace owners and admins can change call settings."
            },
        )
    )
    got = await tools.update_call_settings(client=client, follow_caller_language=True)
    assert "owners and admins" in got["error"]
