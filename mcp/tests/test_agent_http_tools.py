"""HTTP tools are set in the console, not over MCP: their headers hold the
customer's API keys. The agent tools show the saved tools by name only and
never return the signing secret."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
import respx
from jsonschema import Draft202012Validator

from tests.test_update_agent_handover import _BASE_URL, _agent, _real_server

_SAVED = {
    "name": "lookup_order",
    "description": "Find an order.",
    "method": "GET",
    "url": "https://api.example.com/orders",
    "body_mode": "arguments",
    "parameters": {"type": "object", "properties": {}},
    "header_names": ["Authorization"],
    "timeout_seconds": 5,
    "wait_message": None,
}


@pytest.mark.parametrize("tool", ["create_agent", "update_agent"])
async def test_agent_tools_take_no_http_tools(tools_by_name, tool) -> None:
    assert "http_tools" not in tools_by_name[tool].input_schema["properties"]


@respx.mock
async def test_get_agent_shows_saved_tools_without_the_secret(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    body = _agent(aid) | {"http_tools": [_SAVED], "http_tool_secret": "hts_once"}
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=body)
    )
    out = await srv.mcp_app.call_tool("get_agent", {"agent_id": aid})
    result = out.structured_content
    assert "http_tool_secret" not in result
    assert result["http_tools"] == [_SAVED]
    assert "hts_once" not in str(out)


@respx.mock
async def test_list_agents_drops_the_secret(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    body = {"items": [_agent(aid) | {"http_tool_secret": "hts_once"}]}
    respx.get(f"{_BASE_URL}/agents").mock(return_value=httpx.Response(200, json=body))
    out = await srv.mcp_app.call_tool("list_agents", {})
    assert "hts_once" not in str(out)


@respx.mock
@pytest.mark.parametrize("secret", [{}, {"http_tool_secret": None}])
async def test_agent_results_match_their_output_schema(monkeypatch, secret) -> None:
    """A client that checks results refuses one that misses a required field,
    although the write was done."""
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    body = _agent(aid) | {"http_tools": [_SAVED]} | secret
    one = httpx.Response(200, json=body)
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(return_value=one)
    respx.patch(f"{_BASE_URL}/agents/{aid}").mock(return_value=one)
    respx.post(f"{_BASE_URL}/agents").mock(return_value=httpx.Response(201, json=body))
    respx.get(f"{_BASE_URL}/agents").mock(
        return_value=httpx.Response(200, json={"items": [body]})
    )
    schemas = {t.name: t.output_schema for t in await srv.mcp_app.list_tools()}
    for name, args in (
        ("get_agent", {"agent_id": aid}),
        ("list_agents", {}),
        ("create_agent", {"name": "Desk", "system_prompt": "Help."}),
        ("update_agent", {"agent_id": aid, "name": "Desk"}),
    ):
        out = await srv.mcp_app.call_tool(name, args)
        Draft202012Validator(schemas[name]).validate(out.structured_content)
