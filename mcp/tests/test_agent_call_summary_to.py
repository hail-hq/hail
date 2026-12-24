"""``create_agent`` and ``update_agent`` pass ``call_summary_to``: the people
emailed a summary after each call.

Tests go through ``srv.mcp_app.call_tool``: the wrapper, not the inner
function, is what drops an argument it does not know.
"""

from __future__ import annotations

import importlib
import json
from uuid import uuid4

import httpx
import respx

_BASE_URL = "http://hail-test"


async def _real_server(monkeypatch):
    monkeypatch.setattr("hailhq.core.config.settings.hail_auth_url", "")
    monkeypatch.setattr("hailhq.core.config.settings.hail_api_key", "hl_live_test")
    monkeypatch.setattr("hailhq.core.config.settings.hail_api_url", _BASE_URL)
    import hailhq.mcp.server as srv

    return importlib.reload(srv)


def _agent(aid: str, summary_to: list[str]) -> dict:
    return {
        "id": aid,
        "organization_id": str(uuid4()),
        "name": "Front desk",
        "system_prompt": "Answer politely.",
        "first_message": None,
        "ai_disclosure": True,
        "ai_disclosure_line": None,
        "voice_config": {},
        "tools": None,
        "max_duration_seconds": None,
        "handover_max_duration_seconds": None,
        "voice_enabled": True,
        "sms_enabled": True,
        "status": "live",
        "call_summary_to": summary_to,
        "handover_contacts": [],
        "created_at": "2026-10-09T00:00:00+00:00",
        "updated_at": "2026-10-09T00:00:00+00:00",
    }


@respx.mock
async def test_create_agent_passes_call_summary_to(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    member = f"member:{uuid4()}"
    route = respx.post(f"{_BASE_URL}/agents").mock(
        return_value=httpx.Response(201, json=_agent(aid, [member]))
    )
    result = await srv.mcp_app.call_tool(
        "create_agent",
        {"name": "Front desk", "system_prompt": "Help.", "call_summary_to": [member]},
    )
    assert json.loads(route.calls[0].request.read())["call_summary_to"] == [member]
    assert member in json.dumps(
        result[1] if isinstance(result, tuple) else result, default=str
    )


@respx.mock
async def test_update_agent_empty_list_stops_the_emails(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent(aid, []))
    )
    await srv.mcp_app.call_tool(
        "update_agent", {"agent_id": aid, "call_summary_to": []}
    )
    assert json.loads(route.calls[0].request.read()) == {"call_summary_to": []}
