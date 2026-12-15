"""Tests for the call flow tools.

A save replaces the whole flow, so a ``get_call_flow`` result must go back
through ``set_call_flow`` as is, and a stale version or a broken flow must
come back with the API's reason.
"""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import respx
from hailhq.mcp import tools
from hailhq.mcp.hail_client import HailClient
from jsonschema import Draft202012Validator

_BASE_URL = "http://hail-test"
_API_KEY = "test-key"
_NUMBER = str(uuid4())
_AGENT = str(uuid4())
_CONTACT = str(uuid4())
_FLOW_URL = f"{_BASE_URL}/numbers/{_NUMBER}/call-flow"

# Starting flow 3, "AI first, then my phone".
_NODES = [
    {"key": "start", "kind": "start"},
    {"key": "agent", "kind": "agent", "agent_id": _AGENT},
    {"key": "ring", "kind": "ring", "targets": [_CONTACT]},
]
_EDGES = [
    {"from_key": "start", "to_key": "agent", "kind": "next"},
    {"from_key": "agent", "to_key": "ring", "kind": "handover"},
]


@pytest.fixture()
async def client() -> HailClient:
    c = HailClient(base_url=_BASE_URL, api_key=_API_KEY)
    try:
        yield c
    finally:
        await c.aclose()


def _flow_out(version: int = 3) -> dict:
    """A flow as the API returns it."""
    return {
        "nodes": [
            {
                "key": "start",
                "kind": "start",
                "agent_id": None,
                "ring_seconds": None,
                "answer_check": None,
                "targets": [],
                "needs_targets": False,
            },
            {
                "key": "agent",
                "kind": "agent",
                "agent_id": _AGENT,
                "ring_seconds": None,
                "answer_check": None,
                "targets": [],
                "needs_targets": False,
            },
            {
                "key": "ring",
                "kind": "ring",
                "agent_id": None,
                "ring_seconds": 25,
                "answer_check": "press_1",
                "targets": [_CONTACT],
                "needs_targets": True,
            },
        ],
        "edges": _EDGES,
        "layout": {"start": {"x": 0, "y": 0}},
        "show_caller_number": False,
        "recording_enabled": True,
        "language": "es",
        "version": version,
    }


def _valid(tools_by_name, tool: str, result: dict) -> bool:
    return Draft202012Validator(tools_by_name[tool].output_schema).is_valid(result)


@respx.mock
async def test_get_call_flow_matches_its_output_schema(
    client: HailClient, tools_by_name
) -> None:
    respx.get(_FLOW_URL).mock(return_value=httpx.Response(200, json=_flow_out()))
    result = await tools.get_call_flow(client=client, number_id=_NUMBER)
    assert result["version"] == 3
    assert result["nodes"][2]["needs_targets"] is True
    assert _valid(tools_by_name, "get_call_flow", result)
    assert not _valid(tools_by_name, "get_call_flow", {**result, "version": "3"})


@respx.mock
async def test_get_call_flow_without_a_flow_is_not_found(client: HailClient) -> None:
    respx.get(_FLOW_URL).mock(
        return_value=httpx.Response(
            404, json={"detail": "This number has no call flow. Save one first."}
        )
    )
    result = await tools.get_call_flow(client=client, number_id=_NUMBER)
    assert result == {"error": "resource not found"}


@respx.mock
async def test_set_call_flow_first_save_leaves_out_version(
    client: HailClient, tools_by_name
) -> None:
    route = respx.put(_FLOW_URL).mock(
        return_value=httpx.Response(200, json=_flow_out(version=1))
    )
    result = await tools.set_call_flow(
        client=client, number_id=_NUMBER, nodes=_NODES, edges=_EDGES
    )
    body = json.loads(route.calls[0].request.content)
    assert body == {"nodes": _NODES, "edges": _EDGES}
    assert result["version"] == 1
    assert _valid(tools_by_name, "set_call_flow", result)


@respx.mock
async def test_set_call_flow_takes_a_read_flow_back_as_is(client: HailClient) -> None:
    """Every setting a save would reset reaches the API, and the read-only
    ``needs_targets`` is dropped instead of refused."""
    read = _flow_out(version=7)
    route = respx.put(_FLOW_URL).mock(
        return_value=httpx.Response(200, json=_flow_out(version=8))
    )
    result = await tools.set_call_flow(client=client, number_id=_NUMBER, **read)
    assert "error" not in result, result
    body = json.loads(route.calls[0].request.content)
    assert body["version"] == 7
    assert body["show_caller_number"] is False
    assert body["recording_enabled"] is True
    assert body["language"] == "es"
    assert body["layout"] == read["layout"]
    assert all("needs_targets" not in n for n in body["nodes"])


@respx.mock
async def test_set_call_flow_stale_version_returns_the_reason(
    client: HailClient,
) -> None:
    detail = "The call flow changed since you opened it. Reload it and try again."
    respx.put(_FLOW_URL).mock(return_value=httpx.Response(409, json={"detail": detail}))
    result = await tools.set_call_flow(
        client=client, number_id=_NUMBER, nodes=_NODES, edges=_EDGES, version=2
    )
    assert result == {"error": detail}


@respx.mock
async def test_set_call_flow_broken_flow_returns_every_rule(
    client: HailClient,
) -> None:
    detail = [
        {
            "loc": ["body", "nodes", "ring"],
            "msg": "This ring step lists the same person twice. Remove one.",
            "type": "value_error",
        },
        {
            "loc": ["body"],
            "msg": "This flow needs exactly one start. Keep one start step.",
            "type": "value_error",
        },
    ]
    respx.put(_FLOW_URL).mock(return_value=httpx.Response(422, json={"detail": detail}))
    result = await tools.set_call_flow(
        client=client, number_id=_NUMBER, nodes=_NODES, edges=_EDGES
    )
    assert "ring" in result["error"]
    assert "same person twice" in result["error"]
    assert "exactly one start" in result["error"]


@respx.mock
async def test_set_call_flow_bad_shape_is_refused_before_sending(
    client: HailClient,
) -> None:
    catch_all = respx.route().mock(return_value=httpx.Response(500))
    result = await tools.set_call_flow(
        client=client,
        number_id=_NUMBER,
        nodes=[{"key": "start", "kind": "lobby"}],
        edges=[],
    )
    assert catch_all.call_count == 0
    assert result["error"].startswith("nodes.0.kind")


@respx.mock
async def test_delete_call_flow_matches_its_output_schema(
    client: HailClient, tools_by_name
) -> None:
    route = respx.delete(_FLOW_URL).mock(return_value=httpx.Response(204))
    result = await tools.delete_call_flow(client=client, number_id=_NUMBER)
    assert route.call_count == 1
    assert result == {"deleted": True, "number_id": _NUMBER}
    assert _valid(tools_by_name, "delete_call_flow", result)
    assert not _valid(tools_by_name, "delete_call_flow", {**result, "deleted": False})


@respx.mock
async def test_delete_call_flow_unknown_number_is_not_found(
    client: HailClient,
) -> None:
    respx.delete(_FLOW_URL).mock(
        return_value=httpx.Response(404, json={"detail": "number not found"})
    )
    result = await tools.delete_call_flow(client=client, number_id=_NUMBER)
    assert result == {"error": "resource not found"}
