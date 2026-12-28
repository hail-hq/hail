"""``client.knowledge``: add, list, get, delete and search documents."""

from __future__ import annotations

import json
from uuid import uuid4

import hail
import httpx
import respx
from hail import Client

_DOC = {
    "id": str(uuid4()),
    "name": "Inverter manual",
    "content_type": "application/pdf",
    "size_bytes": 12,
    "status": "pending",
    "error": None,
    "piece_count": 0,
    "created_at": "2026-11-21T12:00:00Z",
    "updated_at": "2026-11-21T12:00:00Z",
}


@respx.mock
async def test_add_document_uploads_then_adds(base_url: str, api_key: str) -> None:
    upload_id = str(uuid4())
    upload_url = f"https://uploads.example.test/v1/uploads/{upload_id}?token=t"
    link = respx.post(f"{base_url}/uploads").mock(
        return_value=httpx.Response(
            201, json={"id": upload_id, "upload_url": upload_url}
        )
    )
    put = respx.put(upload_url).mock(
        return_value=httpx.Response(200, json={"id": upload_id})
    )
    add = respx.post(f"{base_url}/knowledge/documents").mock(
        return_value=httpx.Response(201, json=_DOC)
    )
    async with Client(api_key=api_key, base_url=base_url) as client:
        doc = await client.knowledge.add_document(
            filename="manual.pdf",
            content=b"%PDF-1.4 x",
            content_type="application/pdf",
            name="Inverter manual",
        )
    assert doc.status == "pending"
    assert doc.tags == []
    assert json.loads(link.calls[0].request.content)["purpose"] == "knowledge_document"
    assert "authorization" not in put.calls[0].request.headers
    assert put.calls[0].request.content == b"%PDF-1.4 x"
    assert json.loads(add.calls[0].request.content) == {
        "upload_id": upload_id,
        "name": "Inverter manual",
    }


@respx.mock
async def test_list_get_delete_search(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/knowledge/documents").mock(
        return_value=httpx.Response(200, json={"items": [_DOC], "next_cursor": None})
    )
    respx.get(f"{base_url}/knowledge/documents/{_DOC['id']}").mock(
        return_value=httpx.Response(200, json={**_DOC, "status": "ready"})
    )
    deleted = respx.delete(f"{base_url}/knowledge/documents/{_DOC['id']}").mock(
        return_value=httpx.Response(204)
    )
    search = respx.post(f"{base_url}/knowledge/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "document_id": _DOC["id"],
                        "document_name": "Inverter manual",
                        "text": "E-204 means grid voltage out of range.",
                        "page": 4,
                        "row": None,
                        "score": 0.03,
                    }
                ]
            },
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as client:
        assert (await client.knowledge.list_documents()).items[
            0
        ].name == "Inverter manual"
        assert (await client.knowledge.get_document(_DOC["id"])).status == "ready"
        await client.knowledge.delete_document(_DOC["id"])
        hits = await client.knowledge.search("errore E 204", limit=3)
    assert deleted.called
    assert json.loads(search.calls[0].request.content) == {
        "query": "errore E 204",
        "limit": 3,
    }
    assert hits.results[0].page == 4


@respx.mock
async def test_list_and_get_read_document_tags(base_url: str, api_key: str) -> None:
    tagged = {**_DOC, "tags": [{"type": "brand", "value": "Ardent"}]}
    respx.get(f"{base_url}/knowledge/documents").mock(
        return_value=httpx.Response(200, json={"items": [tagged]})
    )
    respx.get(f"{base_url}/knowledge/documents/{_DOC['id']}").mock(
        return_value=httpx.Response(200, json=tagged)
    )
    async with Client(api_key=api_key, base_url=base_url) as client:
        page = await client.knowledge.list_documents()
        doc = await client.knowledge.get_document(_DOC["id"])
    for item in (page.items[0], doc):
        assert [(tag.type, tag.value) for tag in item.tags] == [("brand", "Ardent")]


@respx.mock
async def test_set_tags_find_tags_and_filter_by_tag(
    base_url: str, api_key: str
) -> None:
    doc_id = _DOC["id"]
    tagged = {
        **_DOC,
        "tags": [
            {"type": "brand", "value": "Northgate Solar", "source": "auto"},
            {"type": "serial_id", "value": "NX-3600", "source": "manual"},
        ],
    }
    patch = respx.patch(f"{base_url}/knowledge/documents/{doc_id}/tags").mock(
        return_value=httpx.Response(200, json=tagged)
    )
    find = respx.post(f"{base_url}/knowledge/documents/{doc_id}/tags/find").mock(
        return_value=httpx.Response(202, json={"document_id": doc_id, "parts": 3})
    )
    listed = respx.get(f"{base_url}/knowledge/documents").mock(
        return_value=httpx.Response(200, json={"items": [tagged], "next_cursor": None})
    )
    async with Client(api_key=api_key, base_url=base_url) as client:
        doc = await client.knowledge.set_document_tags(doc_id, "serial_id", ["NX-3600"])
        found = await client.knowledge.find_document_tags(doc_id)
        page = await client.knowledge.list_documents(
            tag_type="serial_id", tag_value="nx 3600"
        )
    assert json.loads(patch.calls[0].request.content) == {
        "type": "serial_id",
        "values": ["NX-3600"],
    }
    assert [(t.value, t.source) for t in doc.tags] == [
        ("Northgate Solar", "auto"),
        ("NX-3600", "manual"),
    ]
    assert found.parts == 3 and str(found.document_id) == doc_id
    assert find.called
    assert dict(listed.calls[0].request.url.params) == {
        "tag_type": "serial_id",
        "tag_value": "nx 3600",
    }
    assert page.items[0].tags[0].source == "auto"


async def test_tag_methods_refuse_an_id_that_is_not_a_uuid(
    base_url: str, api_key: str
) -> None:
    async with Client(api_key=api_key, base_url=base_url) as client:
        for call in (
            client.knowledge.set_document_tags("../x", "brand", []),
            client.knowledge.find_document_tags("../x"),
        ):
            try:
                await call
            except ValueError:
                continue
            raise AssertionError("expected ValueError")


async def test_set_document_tags_refuses_one_string(
    base_url: str, api_key: str
) -> None:
    async with Client(api_key=api_key, base_url=base_url) as client:
        try:
            await client.knowledge.set_document_tags(_DOC["id"], "brand", "Acme")
        except TypeError:
            return
    raise AssertionError("expected TypeError")


def test_tag_models_are_exported() -> None:
    assert hail.KnowledgeTagFindResponse and hail.KnowledgeTagType


def test_document_status_is_text() -> None:
    """``held`` and any later status parse: a new value never breaks an SDK."""
    for status in ("held", "a status added later"):
        doc = hail.KnowledgeDocumentResponse.model_validate({**_DOC, "status": status})
        assert doc.status == status
