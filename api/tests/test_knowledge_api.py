"""The knowledge base API: access, limits, documents, search, isolation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from hailhq.api.deps import get_s3_mail_optional
from hailhq.api.main import app
from hailhq.api.routes import knowledge as knowledge_routes
from hailhq.api.routes import uploads as uploads_routes
from hailhq.core.config import SELF_HOSTED_ORG_ID, settings
from hailhq.core.file_uploads import object_key
from hailhq.core.knowledge import passages
from hailhq.core.knowledge import tagger as tagger_module
from hailhq.core.knowledge.access import agent_uses_knowledge, delete_org_knowledge
from hailhq.core.knowledge.search import vector_literal
from hailhq.core.knowledge.tags import tag_key
from hailhq.core.knowledge.text import terms
from hailhq.core.models import (
    FileUpload,
    KnowledgeDocument,
    KnowledgeDocumentTag,
    Organization,
    OrganizationKnowledge,
    OrganizationMember,
)
from hailhq.core.testing.knowledge import (
    FakeEmbedder,
    add_document_row,
    make_knowledge_xlsx,
    make_test_zip,
)
from sqlalchemy import select, text, update

from .conftest import insert_org_and_key
from .test_auth_jwt import _configure_env, _install_test_jwks

_MD = b"# Warranty\n\nThe NS-5000 inverter has a ten year warranty.\n"
_PDF = "application/pdf"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture()
def s3(monkeypatch: pytest.MonkeyPatch):
    store = AsyncMock()
    app.dependency_overrides[get_s3_mail_optional] = lambda: store
    monkeypatch.setattr(knowledge_routes, "get_s3_mail_optional", lambda: store)
    monkeypatch.setattr(settings, "hail_api_url", "https://api.example.test/")
    try:
        yield store
    finally:
        app.dependency_overrides.pop(get_s3_mail_optional, None)


@pytest.fixture(autouse=True)
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeEmbedder:
    embedder = FakeEmbedder()
    monkeypatch.setattr(passages, "get_embedder", lambda: embedder)
    return embedder


def _auth(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


async def _turn_on(session, org, **limits) -> None:
    session.add(OrganizationKnowledge(organization_id=org, **limits))
    await session.commit()


async def _link(client, plain, content_type="text/markdown"):
    return await client.post(
        "/v1/uploads",
        json={
            "purpose": "knowledge_document",
            "filename": "manual.md",
            "content_type": content_type,
        },
        headers=_auth(plain),
    )


async def _upload(client, plain, data=_MD, content_type="text/markdown") -> str:
    link = (await _link(client, plain, content_type)).json()
    parts = urlsplit(link["upload_url"])
    resp = await client.put(f"{parts.path}?{parts.query}", content=data)
    assert resp.status_code == 200, resp.text
    return link["id"]


async def _stored_upload(session, org, data=_MD) -> FileUpload:
    upload_id = uuid4()
    row = FileUpload(
        id=upload_id,
        organization_id=org,
        purpose="knowledge_document",
        filename="manual.md",
        content_type="text/markdown",
        s3_key=object_key("knowledge_document", org, upload_id) + ".a",
        size_bytes=len(data),
        uploaded_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await session.commit()
    return row


async def _add_document(client, plain, upload, *, name=None):
    response = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id), "name": name},
        headers=_auth(plain),
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    ("suffix", "declared_type", "signed_type", "disposition"),
    [
        (".attempt", "text/markdown", "text/markdown", "attachment"),
        (f".{'a' * 32}", "application/pdf", "application/pdf", "inline"),
        (".attempt", _XLSX, _XLSX, "attachment"),
        (".attempt", "text/html", "application/octet-stream", "attachment"),
    ],
)
async def test_file_redirect_signs_the_stored_key_and_original_filename(
    client,
    async_session,
    org_and_key,
    s3,
    suffix,
    declared_type,
    signed_type,
    disposition,
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload = await _stored_upload(async_session, org)
    key = object_key("knowledge_document", org, upload.id) + suffix
    upload.s3_key = key
    upload.filename = 'folder\\Hällo "manual"'
    upload.content_type = declared_type
    await async_session.commit()
    doc = await _add_document(client, plain, upload, name="Warranty instructions")
    path = f"/v1/knowledge/documents/{doc['id']}/file"
    s3.presign_get.return_value = "https://storage.example.test/signed"

    assert (await client.get(path)).status_code == 401
    other_org, _, other_plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    await _turn_on(async_session, other_org)
    assert (await client.get(path, headers=_auth(other_plain))).status_code == 404
    s3.presign_get.assert_not_awaited()
    response = await client.get(path, headers=_auth(plain), follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "https://storage.example.test/signed"
    assert response.headers["cache-control"] == "no-store"
    s3.presign_get.assert_awaited_once_with(
        key,
        ttl_seconds=300,
        response_content_type=signed_type,
        response_content_disposition=(
            f"{disposition}; filename*=UTF-8''H%C3%A4llo%20%22manual%22"
        ),
        response_cache_control="no-store",
    )


@pytest.mark.parametrize("cdn_signs", [True, False], ids=["signed", "sign-error"])
async def test_file_redirects_to_the_cdn_and_to_storage_when_signing_fails(
    client, async_session, org_and_key, monkeypatch, s3, cdn_signs
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload = await _stored_upload(async_session, org)
    key = upload.s3_key
    doc = await _add_document(client, plain, upload)
    path = f"/v1/knowledge/documents/{doc['id']}/file"
    s3.presign_get.return_value = "https://storage.example.test/signed"
    sign = Mock(
        return_value="https://files.example.test/signed",
        side_effect=None if cdn_signs else ValueError("bad key"),
    )
    monkeypatch.setattr(knowledge_routes, "sign_file_url", sign)

    other_org, _, other_plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    await _turn_on(async_session, other_org)
    assert (await client.get(path, headers=_auth(other_plain))).status_code == 404
    sign.assert_not_called()

    response = await client.get(path, headers=_auth(plain), follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    assert sign.call_args.args == (key,)
    assert sign.call_args.kwargs["ttl_seconds"] == 300
    if cdn_signs:
        assert response.headers["location"] == "https://files.example.test/signed"
        s3.presign_get.assert_not_awaited()
    else:
        assert response.headers["location"] == "https://storage.example.test/signed"


async def test_file_reports_when_storage_initialization_fails(
    client, async_session, org_and_key, monkeypatch, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))

    def unavailable_storage():
        raise OSError("test storage initialization failed")

    app.dependency_overrides[get_s3_mail_optional] = unavailable_storage
    monkeypatch.setattr(knowledge_routes, "get_s3_mail_optional", unavailable_storage)
    response = await client.get(
        f"/v1/knowledge/documents/{doc['id']}/file", headers=_auth(plain)
    )
    assert response.status_code == 503


@pytest.mark.parametrize(
    ("first", "matching", "display"),
    [
        (" Straße  ", "STRASSE", "Straße"),
        ("\u1f88", "\u0391\u0345\u0313", "\u1f88"),
    ],
    ids=["case-folding", "canonical-equivalence"],
)
async def test_brand_tags_reuse_the_first_spelling_within_a_workspace(
    client, async_session, org_and_key, s3, first, matching, display
) -> None:
    org, _, plain = org_and_key
    other_org, _, other_plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    await _turn_on(async_session, org)
    await _turn_on(async_session, other_org)
    documents = [
        await _add_document(
            client, token, await _stored_upload(async_session, workspace)
        )
        for workspace, token in [(org, plain), (org, plain), (other_org, other_plain)]
    ]
    assert all(doc["tags"] == [] for doc in documents)

    for doc, token, value, expected in zip(
        documents,
        [plain, plain, other_plain],
        [first, matching, matching],
        [display, display, matching],
        strict=True,
    ):
        path = f"/v1/knowledge/documents/{doc['id']}"
        tags = [{"type": "brand", "value": expected, "source": "manual"}]
        response = await client.patch(
            f"{path}/tags", json={"type": "brand", "value": value}, headers=_auth(token)
        )
        assert response.status_code == 200, response.text
        assert response.json()["tags"] == tags
        assert (await client.get(path, headers=_auth(token))).json()["tags"] == tags

    listed = await client.get("/v1/knowledge/documents", headers=_auth(plain))
    assert {doc["id"] for doc in listed.json()["items"]} == {
        documents[0]["id"],
        documents[1]["id"],
    }
    assert all(
        doc["tags"] == [{"type": "brand", "value": display, "source": "manual"}]
        for doc in listed.json()["items"]
    )
    for doc in documents[:2]:
        response = await client.delete(
            f"/v1/knowledge/documents/{doc['id']}", headers=_auth(plain)
        )
        assert response.status_code == 204
    remaining = await async_session.execute(
        text("SELECT value FROM knowledge_tag_values")
    )
    assert remaining.scalars().all() == [matching]


async def test_brand_move_replaces_the_value_and_clear_keeps_manual_choice(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    path = f"/v1/knowledge/documents/{doc['id']}/tags"

    for value, expected in [
        ("Ardent", [{"type": "brand", "value": "Ardent", "source": "manual"}]),
        ("Coast", [{"type": "brand", "value": "Coast", "source": "manual"}]),
        (None, []),
        (None, []),
    ]:
        response = await client.patch(
            path, json={"type": "brand", "value": value}, headers=_auth(plain)
        )
        assert response.status_code == 200, response.text
        assert response.json()["tags"] == expected

    assignment = await async_session.execute(
        text(
            "SELECT value_key, is_manual FROM knowledge_document_tags "
            "WHERE document_id = :doc AND type = 'brand'"
        ),
        {"doc": doc["id"]},
    )
    assert assignment.one() == (None, True)
    assert (
        await async_session.scalar(text("SELECT count(*) FROM knowledge_tag_values"))
        == 0
    )

    response = await client.patch(
        path, json={"type": "brand", "value": "Ardent"}, headers=_auth(plain)
    )
    assert response.status_code == 200
    assert await delete_org_knowledge(async_session, org, None) == 1
    for table in ("knowledge_document_tags", "knowledge_tag_values"):
        assert await async_session.scalar(text(f"SELECT count(*) FROM {table}")) == 0


async def test_tag_update_rejects_other_workspaces_and_invalid_values(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    path = f"/v1/knowledge/documents/{doc['id']}/tags"
    _, _, other_plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    body = {"type": "brand", "value": "Ardent"}
    assert (await client.patch(path, json=body)).status_code == 401
    assert (
        await client.patch(path, json=body, headers=_auth(other_plain))
    ).status_code == 404
    for invalid in (
        {"type": "unsupported", "value": "Ardent"},
        {"type": "brand"},
        {"type": "brand", "value": "   "},
        {"type": "brand", "value": "invalid\x00tag"},
    ):
        assert (
            await client.patch(path, json=invalid, headers=_auth(plain))
        ).status_code == 422


@pytest.mark.parametrize(
    ("role", "claims", "expected"),
    [
        ("member", {}, 403),
        ("owner", {}, 200),
        ("admin", {}, 200),
        (None, {"superadmin": True}, 200),
        ("member", {"superadmin": True, "azp": "oauth-client"}, 403),
    ],
    ids=["member", "owner", "admin", "first-party-superadmin", "oauth-member"],
)
async def test_tag_update_requires_a_workspace_admin_for_jwt_users(
    client,
    async_session,
    org_and_key,
    monkeypatch,
    jwks_client_factory,
    base_claims,
    sign_jwt,
    role,
    claims,
    expected,
) -> None:
    _configure_env(monkeypatch)
    _install_test_jwks(monkeypatch, jwks_client_factory)
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    user = uuid4()
    async_session.add(Organization(id=org))
    if role:
        async_session.add(
            OrganizationMember(
                id=uuid4(),
                organization_id=org,
                user_id=user,
                role=role,
                created_at=datetime.now(timezone.utc),
            )
        )
    await async_session.commit()

    token = sign_jwt(
        dict(base_claims(sub=str(user)), activeOrganizationId=str(org), **claims)
    )
    path = f"/v1/knowledge/documents/{doc['id']}"
    response = await client.patch(
        f"{path}/tags",
        json={"type": "brand", "value": "Ardent"},
        headers=_auth(token),
    )
    assert response.status_code == expected, response.text
    read = await client.get(path, headers=_auth(token))
    assert read.status_code == 200
    assert read.json()["tags"] == (
        [{"type": "brand", "value": "Ardent", "source": "manual"}]
        if expected == 200
        else []
    )


async def test_member_api_key_cannot_edit_tags_but_keeps_legacy_document_access(
    client, async_session, org_and_key, s3
) -> None:
    org, key, plain = org_and_key
    await async_session.execute(
        update(OrganizationMember)
        .where(
            OrganizationMember.organization_id == org,
            OrganizationMember.user_id == UUID(key.reference_id),
        )
        .values(role="member")
    )
    await async_session.commit()
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    path = f"/v1/knowledge/documents/{doc['id']}"

    response = await client.patch(
        f"{path}/tags",
        json={"type": "brand", "value": "Ardent"},
        headers=_auth(plain),
    )
    assert response.status_code == 403
    assert (await client.get(path, headers=_auth(plain))).json()["tags"] == []
    assert (await client.delete(path, headers=_auth(plain))).status_code == 204


async def test_self_hosted_shared_key_can_edit_tags(client, async_session, monkeypatch):
    org = SELF_HOSTED_ORG_ID
    plain = "test-shared-key"
    monkeypatch.setattr(settings, "hail_api_key", plain)
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    response = await client.patch(
        f"/v1/knowledge/documents/{doc['id']}/tags",
        json={"type": "brand", "value": "Ardent"},
        headers=_auth(plain),
    )
    assert response.status_code == 200
    assert response.json()["tags"] == [
        {"type": "brand", "value": "Ardent", "source": "manual"}
    ]


def _tag(tag_type: str, value: str, source: str = "manual") -> dict[str, str]:
    return {"type": tag_type, "value": value, "source": source}


async def _auto_tags(session, org, doc_id, tag_type: str, values: list[str]) -> None:
    """Rows the automatic tagging step writes: ``is_manual`` false."""
    for value in values:
        key = tag_key(tag_type, value)
        await session.execute(
            text(
                "INSERT INTO knowledge_tag_values (organization_id, type, value_key, value) "
                "VALUES (:org, :type, :key, :value) ON CONFLICT DO NOTHING"
            ),
            {"org": org, "type": tag_type, "key": key, "value": value},
        )
        await session.execute(
            text(
                "INSERT INTO knowledge_document_tags "
                "(organization_id, document_id, type, value_key, is_manual) "
                "VALUES (:org, :doc, :type, :key, false)"
            ),
            {"org": org, "doc": doc_id, "type": tag_type, "key": key},
        )
    await session.commit()


async def test_a_document_holds_several_values_of_each_type(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    path = f"/v1/knowledge/documents/{doc['id']}/tags"

    response = await client.patch(
        path,
        json={"type": "serial_id", "values": ["NX-5000", "NX-3600", "nx 3600"]},
        headers=_auth(plain),
    )
    assert response.status_code == 200, response.text
    response = await client.patch(
        path,
        json={"type": "brand", "values": ["Northgate Solar", "Ardent"]},
        headers=_auth(plain),
    )
    assert response.status_code == 200, response.text
    assert response.json()["tags"] == [
        _tag("brand", "Ardent"),
        _tag("brand", "Northgate Solar"),
        _tag("serial_id", "NX-3600"),
        _tag("serial_id", "NX-5000"),
    ]

    # A serial ID matches across case, spaces and separators (the first
    # spelling stays); a letter or digit more is another one.
    response = await client.patch(
        path,
        json={"type": "serial_id", "values": ["nx3600", "NX-3600B"]},
        headers=_auth(plain),
    )
    assert [t for t in response.json()["tags"] if t["type"] == "serial_id"] == [
        _tag("serial_id", "NX-3600"),
        _tag("serial_id", "NX-3600B"),
    ]

    # An empty list clears the type and keeps it manual.
    response = await client.patch(
        path, json={"type": "serial_id", "values": []}, headers=_auth(plain)
    )
    assert response.status_code == 200
    assert response.json()["tags"] == [
        _tag("brand", "Ardent"),
        _tag("brand", "Northgate Solar"),
    ]
    rows = await async_session.execute(
        text(
            "SELECT value_key, is_manual FROM knowledge_document_tags "
            "WHERE document_id = :doc AND type = 'serial_id'"
        ),
        {"doc": doc["id"]},
    )
    assert rows.all() == [(None, True)]
    values = await async_session.execute(
        text("SELECT type, value FROM knowledge_tag_values ORDER BY type, value")
    )
    assert values.all() == [("brand", "Ardent"), ("brand", "Northgate Solar")]

    # Values again after a clear: the cleared row goes.
    response = await client.patch(
        path, json={"type": "serial_id", "values": ["NX-3600"]}, headers=_auth(plain)
    )
    rows = await async_session.execute(
        text(
            "SELECT value_key FROM knowledge_document_tags "
            "WHERE document_id = :doc AND type = 'serial_id'"
        ),
        {"doc": doc["id"]},
    )
    assert rows.scalars().all() == ["nx3600"]


async def test_a_long_list_is_written_in_parts(client, async_session, org_and_key):
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    values = [f"NX-{n}" for n in range(2500)]
    response = await client.patch(
        f"/v1/knowledge/documents/{doc['id']}/tags",
        json={"type": "serial_id", "values": values},
        headers=_auth(plain),
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["tags"]) == 2500


async def test_old_value_body_sets_the_list_to_one_value(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    path = f"/v1/knowledge/documents/{doc['id']}/tags"
    await client.patch(
        path,
        json={"type": "brand", "values": ["Ardent", "Coast"]},
        headers=_auth(plain),
    )
    response = await client.patch(
        path, json={"type": "brand", "value": "Northgate Solar"}, headers=_auth(plain)
    )
    assert response.json()["tags"] == [_tag("brand", "Northgate Solar")]
    response = await client.patch(
        path, json={"type": "brand", "value": None}, headers=_auth(plain)
    )
    assert response.json()["tags"] == []
    await client.patch(
        path, json={"type": "brand", "values": ["Coast"]}, headers=_auth(plain)
    )
    response = await client.patch(
        path, json={"type": "brand", "values": None}, headers=_auth(plain)
    )
    assert response.status_code == 200, response.text
    assert response.json()["tags"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"type": "brand", "value": "Ardent", "values": ["Ardent"]},
        {"type": "brand", "values": ["Ardent", "  "]},
        {"type": "brand", "values": ["a" * 256]},
        {"type": "serial_id", "values": ["--/--"]},
        {"type": "serial_id", "value": "N" * 65},
        {"type": "serial_id", "values": "NX-3600"},
    ],
    ids=[
        "value-and-values",
        "blank-item",
        "long-brand",
        "serial-without-letter-or-digit",
        "long-serial",
        "values-not-a-list",
    ],
)
async def test_tag_update_rejects_bad_value_lists(
    client, async_session, org_and_key, body
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    response = await client.patch(
        f"/v1/knowledge/documents/{doc['id']}/tags", json=body, headers=_auth(plain)
    )
    assert response.status_code == 422, response.text


async def test_a_person_edit_replaces_only_that_type_of_automatic_tags(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    await _auto_tags(async_session, org, doc["id"], "brand", ["Northgate Solar"])
    await _auto_tags(async_session, org, doc["id"], "serial_id", ["NX-3600", "NX-5000"])
    path = f"/v1/knowledge/documents/{doc['id']}"
    assert (await client.get(path, headers=_auth(plain))).json()["tags"] == [
        _tag("brand", "Northgate Solar", "auto"),
        _tag("serial_id", "NX-3600", "auto"),
        _tag("serial_id", "NX-5000", "auto"),
    ]

    response = await client.patch(
        f"{path}/tags",
        json={"type": "brand", "values": ["northgate solar", "Ardent"]},
        headers=_auth(plain),
    )
    assert response.status_code == 200, response.text
    # The workspace's first spelling stays; serial IDs stay automatic.
    assert response.json()["tags"] == [
        _tag("brand", "Ardent"),
        _tag("brand", "Northgate Solar"),
        _tag("serial_id", "NX-3600", "auto"),
        _tag("serial_id", "NX-5000", "auto"),
    ]
    manual = await async_session.execute(
        text(
            "SELECT type, bool_and(is_manual) FROM knowledge_document_tags "
            "WHERE document_id = :doc GROUP BY type ORDER BY type"
        ),
        {"doc": doc["id"]},
    )
    assert manual.all() == [("brand", True), ("serial_id", False)]


async def test_list_filters_by_tag_in_any_spelling(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    other_org, _, other_plain = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    await _turn_on(async_session, org)
    await _turn_on(async_session, other_org)
    docs = [
        await _add_document(client, plain, await _stored_upload(async_session, org))
        for _ in range(3)
    ]
    other = await _add_document(
        client, other_plain, await _stored_upload(async_session, other_org)
    )
    await _auto_tags(async_session, org, docs[0]["id"], "serial_id", ["NX-3600"])
    await _auto_tags(async_session, org, docs[1]["id"], "serial_id", ["NX 3600"])
    await _auto_tags(async_session, org, docs[2]["id"], "serial_id", ["NX-3600B"])
    await _auto_tags(async_session, org, docs[2]["id"], "brand", ["Northgate Solar"])
    await _auto_tags(async_session, other_org, other["id"], "serial_id", ["NX-3600"])

    async def listed(**params) -> list[str]:
        ids: list[str] = []
        cursor = None
        while True:
            page = await client.get(
                "/v1/knowledge/documents",
                params={**params, "limit": 1, **({"cursor": cursor} if cursor else {})},
                headers=_auth(plain),
            )
            assert page.status_code == 200, page.text
            ids += [doc["id"] for doc in page.json()["items"]]
            cursor = page.json()["next_cursor"]
            if cursor is None:
                return ids

    assert sorted(await listed(tag_type="serial_id", tag_value="nx3600")) == sorted(
        [docs[0]["id"], docs[1]["id"]]
    )
    assert await listed(tag_type="brand", tag_value="NORTHGATE SOLAR") == [
        docs[2]["id"]
    ]
    assert await listed(tag_type="brand", tag_value="Coast") == []
    for params in (
        {"tag_type": "brand"},
        {"tag_value": "Ardent"},
        {"tag_type": "model", "tag_value": "NX-3600"},
        {"tag_type": "serial_id", "tag_value": "--"},
    ):
        response = await client.get(
            "/v1/knowledge/documents", params=params, headers=_auth(plain)
        )
        assert response.status_code == 422, params


# The console's documents query (hail-website lib/knowledge-queries.ts), word
# for word: it reads the tag tables directly, so their shape must keep it
# working.
_CONSOLE_DOCUMENTS_SQL = """SELECT d.id::text, d.name, d.content_type, d.size_bytes, d.status, d.error, d.created_at,
            COALESCE((
              SELECT json_agg(json_build_object('type', t.type, 'value', v.value) ORDER BY t.type)
                FROM knowledge_document_tags t
                JOIN knowledge_tag_values v USING (organization_id, type, value_key)
               WHERE t.organization_id = d.organization_id AND t.document_id = d.id
            ), '[]'::json) AS tags
       FROM knowledge_documents d
    WHERE d.organization_id = :org
    ORDER BY d.created_at DESC, d.id DESC
    LIMIT 1000"""


async def test_console_documents_query_still_reads_tags(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    path = f"/v1/knowledge/documents/{doc['id']}/tags"
    await client.patch(path, json={"type": "brand", "values": []}, headers=_auth(plain))
    await _auto_tags(async_session, org, doc["id"], "serial_id", ["NX-3600"])
    row = (
        await async_session.execute(text(_CONSOLE_DOCUMENTS_SQL), {"org": org})
    ).one()
    # The cleared brand row has no value and drops out of the join.
    assert row.tags == [{"type": "serial_id", "value": "NX-3600"}]


@pytest.fixture()
def tag_model(monkeypatch):
    """A model that finds one brand and one serial ID in every part."""
    monkeypatch.setattr(knowledge_routes, "tagging_configured", lambda: True)
    answer = AsyncMock(
        return_value={"brands": ["Northgate Solar"], "serial_ids": ["NX-3600"]}
    )
    monkeypatch.setattr(tagger_module, "read_text", answer)
    return answer


async def _ready(session, doc_id) -> None:
    await session.execute(
        update(KnowledgeDocument)
        .where(KnowledgeDocument.id == doc_id)
        .values(status="ready")
    )
    await session.commit()


def _writes(data: bytes):
    """Stands in for ``S3MailClient.fetch_file``."""

    async def fetch_file(key: str, path: str, *, size: int) -> None:
        Path(path).write_bytes(data)

    return fetch_file


async def test_find_tags_in_the_whole_file_replaces_automatic_tags(
    client, async_session, org_and_key, s3, tag_model
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    await _auto_tags(async_session, org, doc["id"], "brand", ["Ardent"])
    path = f"/v1/knowledge/documents/{doc['id']}/tags/find"
    assert (await client.post(path, headers=_auth(plain))).status_code == 409
    await _ready(async_session, UUID(doc["id"]))
    s3.fetch_file = _writes(_MD)

    response = await client.post(path, headers=_auth(plain))
    assert response.status_code == 202, response.text
    assert response.json() == {"document_id": doc["id"], "parts": 1}
    await asyncio.gather(*knowledge_routes._find_tasks)
    read = await client.get(
        f"/v1/knowledge/documents/{doc['id']}", headers=_auth(plain)
    )
    assert read.json()["tags"] == [
        _tag("brand", "Northgate Solar", "auto"),
        _tag("serial_id", "NX-3600", "auto"),
    ]
    count = await async_session.scalar(
        text("SELECT count(*) FROM agent_send_log WHERE channel = 'knowledge_tag'")
    )
    assert count == 1
    assert "NS-5000" in tag_model.call_args.kwargs["prompt"]


async def test_find_tags_says_so_when_the_file_is_too_large_for_its_parts(
    client, async_session, org_and_key, s3, tag_model, monkeypatch
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    await _ready(async_session, UUID(doc["id"]))
    s3.fetch_file = _writes(_MD)

    async def killed(*_args, **_kwargs):
        raise knowledge_routes.PartsNotMade("the tag parts could not be made")

    monkeypatch.setattr(knowledge_routes, "cut_file", killed)
    path = f"/v1/knowledge/documents/{doc['id']}/tags/find"
    response = await client.post(path, headers=_auth(plain))
    assert response.status_code == 409
    assert "too large to read in full" in response.json()["detail"]
    # Not left marked as being read.
    assert (await client.post(path, headers=_auth(plain))).status_code == 409
    assert UUID(doc["id"]) not in knowledge_routes._finding


async def test_find_tags_refuses_members_a_switched_off_base_and_a_used_day(
    client, async_session, org_and_key, s3, tag_model, monkeypatch
) -> None:
    org, key, plain = org_and_key
    await _turn_on(async_session, org)
    doc = await _add_document(client, plain, await _stored_upload(async_session, org))
    await _ready(async_session, UUID(doc["id"]))
    s3.fetch_file = _writes(_MD)
    path = f"/v1/knowledge/documents/{doc['id']}/tags/find"

    monkeypatch.setattr(tagger_module, "DAILY_TAG_CALLS", 0)
    assert (await client.post(path, headers=_auth(plain))).status_code == 429
    monkeypatch.setattr(tagger_module, "DAILY_TAG_CALLS", 1000)

    # More parts than a day can take.
    daily, reserve = knowledge_routes.DAILY_TAG_CALLS, knowledge_routes.WORKER_RESERVE
    monkeypatch.setattr(knowledge_routes, "DAILY_TAG_CALLS", 1)
    monkeypatch.setattr(knowledge_routes, "WORKER_RESERVE", 1)
    response = await client.post(path, headers=_auth(plain))
    assert response.status_code == 409 and "too large" in response.text
    monkeypatch.setattr(knowledge_routes, "DAILY_TAG_CALLS", daily)
    monkeypatch.setattr(knowledge_routes, "WORKER_RESERVE", reserve)

    # Both types set by hand: nothing to find, nothing counted.
    for tag_type in ("brand", "serial_id"):
        await client.patch(
            f"/v1/knowledge/documents/{doc['id']}/tags",
            json={"type": tag_type, "values": []},
            headers=_auth(plain),
        )
    response = await client.post(path, headers=_auth(plain))
    assert response.status_code == 409 and "set by hand" in response.text

    monkeypatch.setattr(knowledge_routes, "tagging_configured", lambda: False)
    assert (await client.post(path, headers=_auth(plain))).status_code == 503
    monkeypatch.setattr(knowledge_routes, "tagging_configured", lambda: True)

    await async_session.execute(
        text("DELETE FROM organization_knowledge WHERE organization_id = :org"),
        {"org": org},
    )
    await async_session.commit()
    assert (await client.post(path, headers=_auth(plain))).status_code == 403
    await _turn_on(async_session, org)

    await async_session.execute(
        update(OrganizationMember)
        .where(
            OrganizationMember.organization_id == org,
            OrganizationMember.user_id == UUID(key.reference_id),
        )
        .values(role="member")
    )
    await async_session.commit()
    assert (await client.post(path, headers=_auth(plain))).status_code == 403
    assert (
        await client.post(
            f"/v1/knowledge/documents/{uuid4()}/tags/find", headers=_auth(plain)
        )
    ).status_code in (403, 404)
    tag_model.assert_not_called()


async def _piece(session, org, doc_id, body: str, ordinal: int = 0) -> None:
    await session.execute(
        text(
            "INSERT INTO knowledge_pieces (document_id, organization_id, ordinal, "
            "text, embedding, embedding_model, terms) VALUES (:d, :o, :n, :t, "
            "CAST(:e AS halfvec), 'fake-embedding', "
            "array_to_tsvector(CAST(:w AS text[])))"
        ),
        {
            "d": doc_id,
            "o": org,
            "n": ordinal,
            "t": body,
            "e": vector_literal(FakeEmbedder().one(body)),
            "w": list(dict.fromkeys(terms(body))),
        },
    )
    await session.commit()


async def test_off_workspace_gets_403_on_search(client, org_and_key, s3) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/v1/knowledge/search", json={"query": "warranty"}, headers=_auth(plain)
    )
    assert resp.status_code == 403
    assert "not turned on" in resp.json()["detail"]
    resp = await client.post(
        "/v1/agents", json={"name": "a", "system_prompt": "p"}, headers=_auth(plain)
    )
    # On by default, saved now; the agent answers from the documents once the
    # knowledge base is on and has one (agent_uses_knowledge, at call time).
    assert resp.status_code == 201 and resp.json()["knowledge"] is True
    # A workspace can always see its own files, to remove them.
    listed = await client.get("/v1/knowledge/documents", headers=_auth(plain))
    assert listed.status_code == 200 and listed.json()["items"] == []
    missing = await client.get(
        f"/v1/knowledge/documents/{uuid4()}", headers=_auth(plain)
    )
    assert missing.status_code == 404


async def test_link_takes_the_workspace_file_limit(
    client, async_session, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org, max_file_bytes=100)
    link = (await _link(client, plain)).json()
    assert link["max_bytes"] == 100
    parts = urlsplit(link["upload_url"])
    resp = await client.put(f"{parts.path}?{parts.query}", content=b"a" * 101)
    assert resp.status_code == 413


async def test_put_checks_the_limit_again(
    client, async_session, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    link = (await _link(client, plain)).json()
    limits = await async_session.get(OrganizationKnowledge, org)
    limits.max_file_bytes = 10
    await async_session.commit()
    parts = urlsplit(link["upload_url"])
    resp = await client.put(f"{parts.path}?{parts.query}", content=b"a" * 11)
    assert resp.status_code == 413
    await async_session.delete(limits)
    await async_session.commit()
    # Off now: the file is still taken, under the held limits.
    resp = await client.put(f"{parts.path}?{parts.query}", content=b"a")
    assert resp.status_code == 200, resp.text


async def test_off_workspace_adds_held_documents(
    client, async_session, org_and_key, s3
) -> None:
    """Before a plan: the file is stored and listed as held, never read or
    searched; the smallest plan's file limit applies."""
    org, _, plain = org_and_key
    link = (await _link(client, plain)).json()
    assert link["max_bytes"] == 25 * 1024 * 1024
    upload_id = await _upload(client, plain)
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": upload_id},
        headers=_auth(plain),
    )
    assert resp.status_code == 201, resp.text
    doc = resp.json()
    assert doc["status"] == "held" and doc["piece_count"] == 0
    listed = (await client.get("/v1/knowledge/documents", headers=_auth(plain))).json()
    assert [(d["id"], d["status"]) for d in listed["items"]] == [(doc["id"], "held")]
    got = await client.get(f"/v1/knowledge/documents/{doc['id']}", headers=_auth(plain))
    assert got.json()["status"] == "held"
    found = await client.post(
        f"/v1/knowledge/documents/{doc['id']}/tags/find", headers=_auth(plain)
    )
    assert found.status_code == 403
    # With the knowledge base on, a new document starts pending as before.
    await _turn_on(async_session, org)
    upload = await _stored_upload(async_session, org)
    assert (await _add_document(client, plain, upload))["status"] == "pending"
    deleted = await client.delete(
        f"/v1/knowledge/documents/{doc['id']}", headers=_auth(plain)
    )
    assert deleted.status_code == 204


async def test_held_documents_take_the_smallest_plan_limits(
    async_session, org_and_key
) -> None:
    from fastapi import HTTPException
    from hailhq.core.knowledge.access import held_limits

    org, _, _ = org_and_key
    limits = held_limits(org)
    assert (
        await knowledge_routes.ensure_room(
            async_session, org, limits, 100 * 1024 * 1024, _PDF
        )
        == 100 * 1024 * 1024
    )
    # A file may fill the plan's storage, and no more.
    with pytest.raises(HTTPException) as no_room:
        await knowledge_routes.ensure_room(
            async_session, org, limits, 100 * 1024 * 1024 + 1, _PDF
        )
    assert no_room.value.status_code == 409
    assert "knowledge base is full" in no_room.value.detail
    for _ in range(5):
        upload = await _stored_upload(async_session, org)
        async_session.add(
            KnowledgeDocument(
                organization_id=org,
                file_upload_id=upload.id,
                name="big.md",
                content_type="text/markdown",
                size_bytes=20 * 1024 * 1024,
                status="held",
            )
        )
    await async_session.commit()
    with pytest.raises(HTTPException) as full:
        await knowledge_routes.ensure_room(async_session, org, limits, 1, _PDF)
    assert full.value.status_code == 409
    # Never added to the session: no knowledge base row appears.
    await async_session.rollback()
    assert await async_session.get(OrganizationKnowledge, org) is None


async def test_put_sniffs_the_declared_type(
    client, async_session, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    link = (await _link(client, plain, "application/pdf")).json()
    parts = urlsplit(link["upload_url"])
    resp = await client.put(f"{parts.path}?{parts.query}", content=b"not a pdf")
    assert resp.status_code == 422
    link = (await _link(client, plain, "text/csv")).json()
    parts = urlsplit(link["upload_url"])
    resp = await client.put(f"{parts.path}?{parts.query}", content=b"a\x00b")
    assert resp.status_code == 422


async def test_storage_full_refuses_links_and_documents(
    client, async_session, org_and_key, s3, monkeypatch
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload = await _stored_upload(async_session, org)
    full = AsyncMock(return_value=True)
    monkeypatch.setattr(uploads_routes, "storage_full", full)
    monkeypatch.setattr(knowledge_routes, "storage_full", full)
    assert (await _link(client, plain)).status_code == 409
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(plain),
    )
    assert resp.status_code == 409 and "storage is full" in resp.json()["detail"]


async def test_add_list_get_delete(client, async_session, org_and_key, s3) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload_id = await _upload(client, plain)
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": upload_id, "name": "Inverter manual"},
        headers=_auth(plain),
    )
    assert resp.status_code == 201, resp.text
    doc = resp.json()
    assert doc["status"] == "pending" and doc["name"] == "Inverter manual"
    again = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": upload_id},
        headers=_auth(plain),
    )
    assert again.status_code == 409
    listed = (await client.get("/v1/knowledge/documents", headers=_auth(plain))).json()
    assert [d["id"] for d in listed["items"]] == [doc["id"]]
    got = await client.get(f"/v1/knowledge/documents/{doc['id']}", headers=_auth(plain))
    assert got.json()["content_type"] == "text/markdown"
    resp = await client.delete(
        f"/v1/knowledge/documents/{doc['id']}", headers=_auth(plain)
    )
    assert resp.status_code == 204
    s3.delete_prefix.assert_awaited()
    assert await async_session.get(FileUpload, upload_id) is None
    assert not (await async_session.execute(select(KnowledgeDocument))).all()


async def test_xlsx_upload_link_creates_a_document_to_read(
    client, async_session, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload_id = await _upload(client, plain, make_knowledge_xlsx(), _XLSX)
    created = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": upload_id, "name": "Parts"},
        headers=_auth(plain),
    )
    assert created.status_code == 201, created.text
    doc = created.json()
    # Read in the background like any other format, not ready at once.
    assert (doc["status"], doc["piece_count"]) == ("pending", 0)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(make_test_zip({"notes.txt": "Not a workbook"}), id="zip"),
        pytest.param(make_knowledge_xlsx()[:-22], id="truncated"),
        pytest.param(make_knowledge_xlsx(manifest_prefix="<!DOCTYPE Types>"), id="dtd"),
    ],
)
async def test_xlsx_upload_link_rejects_invalid_packages_and_allows_retry(
    client, async_session, org_and_key, s3, raw
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    link = await _link(client, plain, _XLSX)
    assert link.status_code == 201
    parts = urlsplit(link.json()["upload_url"])
    path = f"{parts.path}?{parts.query}"
    refused = await client.put(path, content=raw)
    assert refused.status_code == 422, refused.text
    s3.put_attachment.assert_not_awaited()
    retry = await client.put(path, content=make_knowledge_xlsx())
    assert retry.status_code == 200, retry.text


async def test_document_limit(client, async_session, org_and_key, s3) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org, max_documents=1)
    for expected in (201, 409):
        upload = await _stored_upload(async_session, org)
        resp = await client.post(
            "/v1/knowledge/documents",
            json={"upload_id": str(upload.id)},
            headers=_auth(plain),
        )
        assert resp.status_code == expected


async def test_workspaces_never_see_each_other(
    client, async_session, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    other, _, other_plain = await insert_org_and_key(
        async_session, org_name="Globex", org_slug="globex"
    )
    await _turn_on(async_session, org)
    await _turn_on(async_session, other)
    upload = await _stored_upload(async_session, other)
    # Another workspace's upload cannot be added.
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(plain),
    )
    assert resp.status_code == 404
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(other_plain),
    )
    doc_id = resp.json()["id"]
    await _piece(async_session, other, doc_id, "Error E-204 means grid voltage.")
    for path in (f"/v1/knowledge/documents/{doc_id}",):
        assert (await client.get(path, headers=_auth(plain))).status_code == 404
        assert (await client.delete(path, headers=_auth(plain))).status_code == 404
    listed = await client.get("/v1/knowledge/documents", headers=_auth(plain))
    assert listed.json()["items"] == []
    mine = await client.post(
        "/v1/knowledge/search", json={"query": "error E-204"}, headers=_auth(plain)
    )
    assert mine.json()["results"] == []
    theirs = await client.post(
        "/v1/knowledge/search",
        json={"query": "error E-204"},
        headers=_auth(other_plain),
    )
    assert theirs.json()["results"][0]["text"].startswith("Error E-204")


async def _sheet(session, org, name, pieces, *, codes=(), rows=False) -> None:
    """A ready document of ``pieces`` (table rows when ``rows``), tagged
    with the serial IDs ``codes``."""
    upload = await _stored_upload(session, org)
    doc = KnowledgeDocument(
        organization_id=org,
        file_upload_id=upload.id,
        name=name,
        content_type="text/markdown",
        size_bytes=1,
        status="ready",
    )
    session.add(doc)
    await session.flush()
    for n, body in enumerate(pieces):
        await session.execute(
            text(
                "INSERT INTO knowledge_pieces (document_id, organization_id, "
                "ordinal, csv_row, text, embedding, embedding_model, terms) "
                "VALUES (:d, :o, :n, :r, :t, CAST(:e AS halfvec), "
                "'fake-embedding', array_to_tsvector(CAST(:w AS text[])))"
            ),
            {
                "d": doc.id,
                "o": org,
                "n": n,
                "r": n * 25 + 2 if rows else None,
                "t": body,
                "e": vector_literal(FakeEmbedder().one(body)),
                "w": list(dict.fromkeys(terms(body))),
            },
        )
    for code in codes:
        key = tag_key("serial_id", code)
        await session.execute(
            text(
                "INSERT INTO knowledge_tag_values (organization_id, type, "
                "value_key, value) VALUES (:o, 'serial_id', :k, :v) "
                "ON CONFLICT DO NOTHING"
            ),
            {"o": org, "k": key, "v": code},
        )
        session.add(
            KnowledgeDocumentTag(
                organization_id=org,
                document_id=doc.id,
                type="serial_id",
                value_key=key,
                is_manual=False,
            )
        )
    await session.commit()


async def test_search_returns_what_a_reply_agent_reads(
    client, async_session, org_and_key
) -> None:
    """The console's "Try a question" shows the pieces a text or email
    agent gets, in the reply's order: the code step and the text around
    the best hit, not the plain search's best 5."""
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    await _sheet(
        async_session,
        org,
        "serials.csv",
        [
            " | ".join(f"SN{n:05d} | NG-K4000-LV" for n in range(start, start + 25))
            for start in range(0, 200, 25)
        ],
        rows=True,
    )
    await _sheet(
        async_session,
        org,
        "ng-k4000-lv.md",
        [
            "NG-K4000-LV wall charger. Single phase.",
            "Output: 230 V, rated current 32 A, power 7.4 kW.",
            "Cable: 6 m type 2 cable included. Warranty: 3 years.",
        ],
        codes=["NG-K4000-LV"],
    )
    query = "What is the rated current of the NG-K4000-LV?"
    found = await client.post(
        "/v1/knowledge/search", json={"query": query}, headers=_auth(plain)
    )
    assert found.status_code == 200
    texts = [r["text"] for r in found.json()["results"]]
    reply = await passages.reply_pieces(org, query, codes=passages.CodeSearch(org))
    assert reply is not None
    assert texts == [h.piece.text for h in reply[1]]


async def test_search_skips_filler_like_an_agent(
    client, async_session, org_and_key
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    await _sheet(
        async_session, org, "hours.md", ["Thanks for calling. Opening hours: 9 to 17."]
    )
    found = await client.post(
        "/v1/knowledge/search", json={"query": "okay, thanks"}, headers=_auth(plain)
    )
    assert found.status_code == 200 and found.json()["results"] == []


async def test_search_finds_one_typed_word(client, async_session, org_and_key) -> None:
    """A keyword, or a serial of letters only, is one word: it is searched."""
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    await _sheet(
        async_session,
        org,
        "units.md",
        ["Unit QXRTVMPLZB: wall charger, sold 2025.", "Warranty: 3 years."],
    )
    for query, start in (("QXRTVMPLZB", "Unit QXRTVMPLZB"), ("warranty", "Warranty")):
        found = await client.post(
            "/v1/knowledge/search", json={"query": query}, headers=_auth(plain)
        )
        assert found.status_code == 200
        assert any(r["text"].startswith(start) for r in found.json()["results"]), query


async def test_search_falls_back_to_keywords_on_embedding_error(
    client, async_session, org_and_key, fake
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload = await _stored_upload(async_session, org)
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(plain),
    )
    await _piece(async_session, org, resp.json()["id"], "Error E-204 means grid.")
    fake.fail = True
    found = await client.post(
        "/v1/knowledge/search", json={"query": "error E-204"}, headers=_auth(plain)
    )
    assert found.status_code == 200
    assert found.json()["results"][0]["text"].startswith("Error E-204")
    assert fake.calls == 1


async def test_agent_knowledge_switch(client, async_session, org_and_key) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    resp = await client.post(
        "/v1/agents",
        json={"name": "a", "system_prompt": "p", "knowledge": True},
        headers=_auth(plain),
    )
    assert resp.status_code == 201 and resp.json()["knowledge"] is True
    agent_id = resp.json()["id"]
    await async_session.delete(await async_session.get(OrganizationKnowledge, org))
    await async_session.commit()
    resp = await client.patch(
        f"/v1/agents/{agent_id}", json={"knowledge": False}, headers=_auth(plain)
    )
    assert resp.status_code == 200 and resp.json()["knowledge"] is False
    resp = await client.patch(
        f"/v1/agents/{agent_id}", json={"knowledge": True}, headers=_auth(plain)
    )
    assert resp.status_code == 200 and resp.json()["knowledge"] is True
    assert not await agent_uses_knowledge(async_session, org, UUID(agent_id))
    await _turn_on(async_session, org)
    # On, but nothing to answer from yet.
    assert not await agent_uses_knowledge(async_session, org, UUID(agent_id))
    await add_document_row(async_session, org)
    await async_session.commit()
    assert await agent_uses_knowledge(async_session, org, UUID(agent_id))


async def test_busy_upload_answers_503(
    client, async_session, session_factory, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    upload = await _stored_upload(async_session, org)
    async with session_factory() as holder:
        await holder.execute(
            select(FileUpload).where(FileUpload.id == upload.id).with_for_update()
        )
        resp = await client.post(
            "/v1/knowledge/documents",
            json={"upload_id": str(upload.id)},
            headers=_auth(plain),
        )
        await holder.rollback()
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "5"


async def test_workspace_byte_cap_refuses_links_and_documents(
    client, async_session, org_and_key, s3
) -> None:
    """A workspace whose files reach its own max_total_bytes (set from its
    plan) cannot add more. File sizes count, not the stored text."""
    org, _, plain = org_and_key
    await _turn_on(async_session, org, max_total_bytes=1000, source="plan")
    held = await _stored_upload(async_session, org)
    async_session.add(
        KnowledgeDocument(
            organization_id=org,
            file_upload_id=held.id,
            name="held.md",
            content_type="text/markdown",
            size_bytes=1000,
            status="ready",
            stored_bytes=10,
        )
    )
    await async_session.commit()
    resp = await _link(client, plain)
    assert resp.status_code == 409 and "knowledge base is full" in resp.text
    upload = await _stored_upload(async_session, org)
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(plain),
    )
    assert resp.status_code == 409 and "knowledge base is full" in resp.text


async def test_workspace_byte_cap_counts_the_new_file(
    client, async_session, org_and_key, s3
) -> None:
    """A file that would take the workspace's files past its cap is refused;
    one that fits is added."""
    org, _, plain = org_and_key
    upload = await _stored_upload(async_session, org)
    await _turn_on(
        async_session, org, max_total_bytes=upload.size_bytes - 1, source="plan"
    )
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(plain),
    )
    assert resp.status_code == 409 and "knowledge base is full" in resp.text
    limits = await async_session.get(OrganizationKnowledge, org)
    limits.max_total_bytes = upload.size_bytes
    await async_session.commit()
    resp = await client.post(
        "/v1/knowledge/documents",
        json={"upload_id": str(upload.id)},
        headers=_auth(plain),
    )
    assert resp.status_code == 201


async def test_no_workspace_byte_cap_by_default(
    client, async_session, org_and_key, s3
) -> None:
    org, _, plain = org_and_key
    await _turn_on(async_session, org)
    row = await async_session.get(OrganizationKnowledge, org)
    assert row.max_total_bytes is None and row.source == "staff"
    assert (await _link(client, plain)).status_code == 201
