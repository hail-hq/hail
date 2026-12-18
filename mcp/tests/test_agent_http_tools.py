"""HTTP tools are set in the console, not over MCP: their headers hold the
customer's API keys. The agent tools show the saved tools as summaries and
never return the signing secret."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
import respx
from hailhq.core.agent_tools.registry import integration_tool_names, known_tool_names
from jsonschema import Draft202012Validator
from mcp.server.mcpserver.exceptions import ToolError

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
    assert result["http_tools"] == [
        {"name": "lookup_order", "method": "GET", "body_mode": "arguments"}
    ]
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
        record = out.structured_content
        if name == "list_agents":
            record = record["items"][0]
        assert record["http_tools"] == [
            {"name": "lookup_order", "method": "GET", "body_mode": "arguments"}
        ]
        assert _SAVED["url"] not in str(out)
        definitions = schemas[name]["$defs"]
        summary = definitions["HttpToolSummary"]["properties"]
        assert set(summary) == {"name", "method", "body_mode"}


@pytest.mark.parametrize("name", ["place_call", "create_agent", "update_agent"])
async def test_only_registered_settings_are_selectable(tools_by_name, name):
    props = tools_by_name[name].input_schema["properties"]
    fields = {"tools": known_tool_names()}
    if name != "place_call":
        fields["integration_tools"] = integration_tool_names()
    for field, allowed in fields.items():
        validator = Draft202012Validator(props[field])
        assert validator.is_valid(sorted(allowed))
        assert validator.is_valid([])
        assert validator.is_valid(None)
        assert not validator.is_valid([_SAVED["name"]])


@respx.mock
@pytest.mark.parametrize(
    "name, field",
    [
        ("place_call", "tools"),
        ("create_agent", "tools"),
        ("create_agent", "integration_tools"),
        ("update_agent", "tools"),
        ("update_agent", "integration_tools"),
    ],
)
async def test_cannot_select_a_custom_http_operation(monkeypatch, name, field):
    srv = await _real_server(monkeypatch)
    args = {
        "place_call": {
            "to": "<recipient>",
            "recipient_consent": True,
            "system_prompt": "Help.",
        },
        "create_agent": {"name": "Desk", "system_prompt": "Help."},
        "update_agent": {"agent_id": str(uuid4())},
    }
    with pytest.raises(ToolError, match=field):
        await srv.mcp_app.call_tool(name, args[name] | {field: [_SAVED["name"]]})
    assert not respx.calls
