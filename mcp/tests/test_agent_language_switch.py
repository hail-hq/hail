"""The agent ``follow_caller_language`` switch through MCP."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import respx

from tests.test_update_agent_handover import _BASE_URL, _agent, _real_server


@respx.mock
@pytest.mark.parametrize(
    ("given", "sent"), [({}, None), ({"follow_caller_language": True}, True)]
)
async def test_create_agent_stays_in_one_language_unless_turned_on(
    monkeypatch, given, sent
) -> None:
    """Off by default: the API's own default applies; only ``true`` is sent."""
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    route = respx.post(f"{_BASE_URL}/agents").mock(
        return_value=httpx.Response(
            201, json=_agent(aid) | {"follow_caller_language": sent is True}
        )
    )
    await srv.mcp_app.call_tool(
        "create_agent", {"name": "Front desk", "system_prompt": "Answer.", **given}
    )
    body = json.loads(route.calls[0].request.read())
    assert body.get("follow_caller_language") is sent
