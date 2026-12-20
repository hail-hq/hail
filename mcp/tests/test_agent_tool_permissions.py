"""An agent's tool permissions stay out of MCP.

The tools a call agent may use (built-in, integration and HTTP tools) are set
in the console, API, CLI and SDK. No MCP tool takes or returns them, and no
MCP tool text names a call agent tool that is not itself an MCP tool. A tool
that lists other tools' names reads as one that runs operations the client
cannot see, and an HTTP tool's headers hold the customer's API keys.
"""

from __future__ import annotations

import json
import re
from uuid import uuid4

import httpx
import pytest
import respx
from hailhq.core.agent_tools.registry import integration_tool_names, known_tool_names
from jsonschema import Draft202012Validator

from tests.test_update_agent_handover import _BASE_URL, _agent, _real_server

_PERMISSION_FIELDS = {"tools", "integration_tools", "http_tools", "http_tool_secret"}

_SAVED_HTTP_TOOL = {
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


def _property_names(schema: object) -> set[str]:
    """Every property name anywhere in a JSON schema, $defs included."""
    found: set[str] = set()
    if isinstance(schema, dict):
        if isinstance(schema.get("properties"), dict):
            found |= set(schema["properties"])
        for value in schema.values():
            found |= _property_names(value)
    elif isinstance(schema, list):
        for value in schema:
            found |= _property_names(value)
    return found


async def test_no_tool_takes_or_returns_tool_permissions(tools_by_name) -> None:
    for name, tool in tools_by_name.items():
        fields = _property_names(tool.input_schema) | _property_names(
            tool.output_schema or {}
        )
        assert not fields & _PERMISSION_FIELDS, (name, fields & _PERMISSION_FIELDS)


async def test_no_tool_text_names_a_call_agent_tool(tools_by_name) -> None:
    """Call agent tools that share a name with an MCP tool (send_sms) are fine:
    the client sees those."""
    hidden = (known_tool_names() | integration_tool_names()) - set(tools_by_name)
    for name, tool in tools_by_name.items():
        text = json.dumps(
            [tool.description, tool.input_schema, tool.output_schema or {}]
        )
        named = {t for t in hidden if re.search(rf"\b{re.escape(t)}\b", text)}
        assert not named, (name, named)


@respx.mock
@pytest.mark.parametrize("secret", [{}, {"http_tool_secret": "hts_once"}])
async def test_agent_results_leave_out_tool_permissions(monkeypatch, secret) -> None:
    monkeypatch.setattr(
        "hailhq.core.config.settings.hail_base_url", "https://hail.example"
    )
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    body = (
        _agent(aid)
        | {
            "tools": ["send_sms"],
            "integration_tools": ["zendesk_find_tickets"],
            "http_tools": [_SAVED_HTTP_TOOL],
        }
        | secret
    )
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
        assert not set(record) & _PERMISSION_FIELDS, name
        assert record["console_url"] == f"https://hail.example/console/agents/{aid}"
        for leaked in ("hts_once", _SAVED_HTTP_TOOL["url"], "zendesk_find_tickets"):
            assert leaked not in str(out), (name, leaked)
