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
    "transcript_enabled": True,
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
        ({"transcript_enabled": False}, {"transcript_enabled": False}),
        (
            {"transcript_enabled": True, "transcript_retention_days": 7},
            {"transcript_enabled": True, "transcript_retention_days": 7},
        ),
        ({"transcript_retention_days": 30}, {"transcript_retention_days": 30}),
        (
            {"clear_fields": ["recording_retention_days"]},
            {"recording_retention_days": None},
        ),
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


@pytest.mark.parametrize("switch", [False, True])
@respx.mock
async def test_a_true_or_false_is_never_read_as_transcript_days(
    monkeypatch, switch
) -> None:
    """The switch is ``transcript_enabled``: the server refuses a true or
    false as days and sends nothing."""
    from tests.test_update_agent_handover import _BASE_URL as base
    from tests.test_update_agent_handover import _real_server

    srv = await _real_server(monkeypatch)
    route = respx.patch(f"{base}/call-settings").mock(
        return_value=httpx.Response(200, json=_SETTINGS)
    )
    with pytest.raises(Exception, match="transcript_retention_days"):
        await srv.mcp_app.call_tool(
            "update_call_settings", {"transcript_retention_days": switch}
        )
    assert not route.called


@respx.mock
async def test_zero_is_no_transcript_period(monkeypatch) -> None:
    """Transcripts are turned off with ``transcript_enabled``; 0 days is
    refused and nothing is sent."""
    from tests.test_update_agent_handover import _BASE_URL as base
    from tests.test_update_agent_handover import _real_server

    srv = await _real_server(monkeypatch)
    route = respx.patch(f"{base}/call-settings").mock(
        return_value=httpx.Response(200, json=_SETTINGS)
    )
    with pytest.raises(Exception, match="transcript_retention_days"):
        await srv.mcp_app.call_tool(
            "update_call_settings", {"transcript_retention_days": 0}
        )
    assert not route.called
    await srv.mcp_app.call_tool("update_call_settings", {"transcript_enabled": False})
    assert json.loads(route.calls[0].request.read()) == {"transcript_enabled": False}
