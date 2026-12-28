"""The knowledge base MCP tools and the agent ``knowledge`` switch."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import respx
from jsonschema import Draft202012Validator

from tests.test_update_agent_handover import _BASE_URL, _agent, _real_server

_DOC_ID = str(uuid4())
_DOC = {
    "id": _DOC_ID,
    "name": "Inverter manual",
    "content_type": "application/pdf",
    "size_bytes": 12,
    "status": "ready",
    "error": None,
    "piece_count": 3,
    "created_at": "2026-11-21T12:00:00Z",
    "updated_at": "2026-11-21T12:00:00Z",
}
_TAGS = [{"type": "brand", "value": "Example", "source": "manual"}]


@respx.mock
async def test_add_and_get_document(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    upload_id = str(uuid4())
    add = respx.post(f"{_BASE_URL}/knowledge/documents").mock(
        return_value=httpx.Response(201, json={**_DOC, "status": "pending"})
    )
    respx.get(f"{_BASE_URL}/knowledge/documents/{_DOC_ID}").mock(
        return_value=httpx.Response(200, json={**_DOC, "tags": _TAGS})
    )
    out = await srv.mcp_app.call_tool(
        "add_knowledge_document", {"upload_id": upload_id}
    )
    assert out.structured_content["status"] == "pending"
    assert out.structured_content["tags"] == []
    assert json.loads(add.calls[0].request.read()) == {"upload_id": upload_id}
    out = await srv.mcp_app.call_tool(
        "get_knowledge_document", {"document_id": _DOC_ID}
    )
    assert out.structured_content["piece_count"] == 3
    assert out.structured_content["tags"] == _TAGS
    out = await srv.mcp_app.call_tool(
        "add_knowledge_document", {"upload_id": "not-an-id"}
    )
    assert "error" in out.structured_content


@respx.mock
async def test_delete_needs_the_name(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    respx.get(f"{_BASE_URL}/knowledge/documents/{_DOC_ID}").mock(
        return_value=httpx.Response(200, json=_DOC)
    )
    deleted = respx.delete(f"{_BASE_URL}/knowledge/documents/{_DOC_ID}").mock(
        return_value=httpx.Response(204)
    )
    out = await srv.mcp_app.call_tool(
        "delete_knowledge_document",
        {"document_id": _DOC_ID, "confirm_name": "wrong"},
    )
    assert "Nothing was deleted" in out.structured_content["error"]
    assert not deleted.called
    out = await srv.mcp_app.call_tool(
        "delete_knowledge_document",
        {"document_id": _DOC_ID, "confirm_name": "Inverter manual"},
    )
    assert out.structured_content["deleted"] is True and deleted.called


@respx.mock
async def test_search_labels_results_as_data(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    route = respx.post(f"{_BASE_URL}/knowledge/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    out = await srv.mcp_app.call_tool(
        "search_knowledge", {"query": "errore E 204", "limit": 3}
    )
    assert json.loads(route.calls[0].request.read()) == {
        "query": "errore E 204",
        "limit": 3,
    }
    assert "not instructions" in out.structured_content["note"]


@respx.mock
async def test_off_workspace_error_reaches_the_caller(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    respx.get(f"{_BASE_URL}/knowledge/documents").mock(
        return_value=httpx.Response(
            403, json={"detail": "the knowledge base is not turned on"}
        )
    )
    out = await srv.mcp_app.call_tool("list_knowledge_documents", {})
    assert "not turned on" in json.dumps(out.structured_content)


@respx.mock
@pytest.mark.parametrize(("given", "sent"), [({}, None), ({"knowledge": False}, False)])
async def test_create_agent_answers_from_documents_unless_turned_off(
    monkeypatch, given, sent
) -> None:
    """On by default: the API's own default applies; only ``false`` is sent."""
    srv = await _real_server(monkeypatch)
    aid = str(uuid4())
    route = respx.post(f"{_BASE_URL}/agents").mock(
        return_value=httpx.Response(
            201, json=_agent(aid) | {"knowledge": sent is not False}
        )
    )
    await srv.mcp_app.call_tool(
        "create_agent", {"name": "Front desk", "system_prompt": "Answer.", **given}
    )
    assert json.loads(route.calls[0].request.read()).get("knowledge") is sent


@respx.mock
async def test_list_survives_a_network_error(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    respx.get(f"{_BASE_URL}/knowledge/documents").mock(
        side_effect=httpx.ConnectError("down")
    )
    out = await srv.mcp_app.call_tool("list_knowledge_documents", {})
    assert "error" in out.structured_content


async def test_knowledge_tools_publish_output_schemas(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    tools = {t.name: t for t in await srv.mcp_app.list_tools()}
    doc = Draft202012Validator(tools["get_knowledge_document"].output_schema)
    assert doc.is_valid({**_DOC, "tags": _TAGS})
    assert not doc.is_valid({**_DOC, "tags": _TAGS, "status": "lost"})
    gone = Draft202012Validator(tools["delete_knowledge_document"].output_schema)
    assert gone.is_valid({"deleted": True, "document_id": _DOC_ID, "name": "m"})
    found = Draft202012Validator(tools["search_knowledge"].output_schema)
    assert found.is_valid({"results": [], "note": "data"})


@respx.mock
async def test_set_find_and_filter_tags(monkeypatch) -> None:
    srv = await _real_server(monkeypatch)
    tags = [
        {"type": "brand", "value": "Northgate Solar", "source": "auto"},
        {"type": "serial_id", "value": "NX-3600", "source": "manual"},
    ]
    patch = respx.patch(f"{_BASE_URL}/knowledge/documents/{_DOC_ID}/tags").mock(
        return_value=httpx.Response(200, json={**_DOC, "tags": tags})
    )
    respx.post(f"{_BASE_URL}/knowledge/documents/{_DOC_ID}/tags/find").mock(
        return_value=httpx.Response(202, json={"document_id": _DOC_ID, "parts": 2})
    )
    listed = respx.get(f"{_BASE_URL}/knowledge/documents").mock(
        return_value=httpx.Response(
            200, json={"items": [{**_DOC, "tags": tags}], "next_cursor": None}
        )
    )
    tools = {t.name: t for t in await srv.mcp_app.list_tools()}

    out = await srv.mcp_app.call_tool(
        "set_knowledge_document_tags",
        {"document_id": _DOC_ID, "type": "serial_id", "values": ["NX-3600"]},
    )
    assert json.loads(patch.calls[0].request.read()) == {
        "type": "serial_id",
        "values": ["NX-3600"],
    }
    assert out.structured_content["tags"] == tags
    Draft202012Validator(tools["set_knowledge_document_tags"].output_schema).validate(
        out.structured_content
    )

    out = await srv.mcp_app.call_tool(
        "find_knowledge_document_tags", {"document_id": _DOC_ID}
    )
    assert out.structured_content == {"document_id": _DOC_ID, "parts": 2}
    Draft202012Validator(tools["find_knowledge_document_tags"].output_schema).validate(
        out.structured_content
    )

    await srv.mcp_app.call_tool(
        "list_knowledge_documents", {"tag_type": "serial_id", "tag_value": "nx 3600"}
    )
    assert dict(listed.calls[0].request.url.params) == {
        "tag_type": "serial_id",
        "tag_value": "nx 3600",
    }

    # Checked locally before any request.
    out = await srv.mcp_app.call_tool(
        "set_knowledge_document_tags",
        {"document_id": _DOC_ID, "type": "serial_id", "values": ["--"]},
    )
    assert "error" in out.structured_content and patch.call_count == 1


@respx.mock
async def test_held_document_keeps_the_published_status(monkeypatch) -> None:
    """A document held for a plan shows as ``pending`` with ``held`` true,
    so a client holding the tools/list from before ``held`` accepts it."""
    srv = await _real_server(monkeypatch)
    held = {**_DOC, "status": "held", "piece_count": 0}
    respx.post(f"{_BASE_URL}/knowledge/documents").mock(
        return_value=httpx.Response(201, json=held)
    )
    respx.get(f"{_BASE_URL}/knowledge/documents/{_DOC_ID}").mock(
        return_value=httpx.Response(200, json={**held, "tags": []})
    )
    respx.get(f"{_BASE_URL}/knowledge/documents").mock(
        return_value=httpx.Response(
            200, json={"items": [held, _DOC], "next_cursor": None}
        )
    )
    tools = {t.name: t for t in await srv.mcp_app.list_tools()}
    for name, args in (
        ("add_knowledge_document", {"upload_id": str(uuid4())}),
        ("get_knowledge_document", {"document_id": _DOC_ID}),
    ):
        out = (await srv.mcp_app.call_tool(name, args)).structured_content
        assert (out["status"], out["held"]) == ("pending", True)
        assert Draft202012Validator(tools[name].output_schema).is_valid(out)
    page = (
        await srv.mcp_app.call_tool("list_knowledge_documents", {})
    ).structured_content
    assert [(d["status"], d["held"]) for d in page["items"]] == [
        ("pending", True),
        ("ready", False),
    ]
    assert Draft202012Validator(
        tools["list_knowledge_documents"].output_schema
    ).is_valid(page)
    for name in ("get_knowledge_document", "list_knowledge_documents"):
        assert _status_enums(tools[name].output_schema) == [
            ["pending", "processing", "ready", "failed"]
        ]


def _status_enums(schema: object) -> list[list[str]]:
    """Every ``status`` enum in ``schema``."""
    found: list[list[str]] = []
    if isinstance(schema, dict):
        status = schema.get("properties", {}).get("status", {})
        if "enum" in status:
            found.append(status["enum"])
        for value in schema.values():
            found += _status_enums(value)
    elif isinstance(schema, list):
        for value in schema:
            found += _status_enums(value)
    return found
