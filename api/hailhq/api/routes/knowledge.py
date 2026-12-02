"""The knowledge base: documents an organization's agents answer from.

Add a file with an upload link (``POST /uploads`` with purpose
``knowledge_document``, then the PUT), then ``POST /knowledge/documents``
with its id. XLSX files are ready to open as soon as they are stored. For
other formats, the ingest worker (``hailhq.core.knowledge.ingest``) reads
the file in the background: ``pending``, ``processing``, then ``ready``
or ``failed``. ``DELETE`` removes the file and its pieces.
``POST /knowledge/search`` runs the same hybrid search the text and email
agents use.

Adding and searching need the workspace's knowledge base (a plan on Hail's
cloud; on a self-hosted Hail, the operator turns it on): until then they
answer 403 (``knowledge_off_detail``). Existing documents can still be
opened, tagged and removed while it is off. The workspace's document limit
and Hail's global storage cap are checked under the workspace's knowledge
lock, so two requests never both take the last slot. Every query filters
on the caller's organization.
"""

from __future__ import annotations

import logging
from typing import Annotated
from unicodedata import normalize
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi import status as http_status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import (
    Principal,
    get_current_principal,
    get_s3_mail_optional,
    organization_member_role,
)
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.core.db import get_session
from hailhq.core.file_uploads import (
    KNOWLEDGE_FILE_TYPES,
    KNOWLEDGE_MAX_FILE_BYTES,
    XLSX_TYPE,
    delete_upload_objects,
)
from hailhq.core.knowledge.access import (
    STORAGE_FULL,
    WORKSPACE_FULL,
    documents_full_detail,
    knowledge_limits,
    knowledge_lock,
    knowledge_off_detail,
    prune_unused_tag_values,
    storage_full,
    workspace_full,
)
from hailhq.core.knowledge.embed import EmbeddingUnavailable, get_embedder
from hailhq.core.knowledge.search import search_pieces
from hailhq.core.models import (
    FileUpload,
    KnowledgeDocument,
    KnowledgeDocumentTag,
    KnowledgeTagValue,
    OrganizationKnowledge,
)
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.schemas import (
    KnowledgeDocumentCreate,
    KnowledgeDocumentListResponse,
    KnowledgeDocumentResponse,
    KnowledgeDocumentTagResponse,
    KnowledgeDocumentTagUpdate,
    KnowledgeSearchRequest,
    KnowledgeSearchResponse,
    KnowledgeSearchResult,
)
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/knowledge",
    tags=["knowledge"],
    responses={
        **GENERAL_RATE_LIMITED_RESPONSES,
    },
)

_OFF = {
    403: {
        "description": (
            "The knowledge base is not turned on for this workspace. On Hail's "
            "cloud it comes with the Pro, Business and Enterprise plans; on a "
            "self-hosted Hail, the operator turns it on."
        )
    }
}

_NOT_FOUND = "knowledge document not found"
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 100


async def knowledge_on(db: AsyncSession, org: UUID) -> OrganizationKnowledge:
    """The workspace's knowledge limits; 403 when the knowledge base is off."""
    limits = await knowledge_limits(db, org)
    if limits is None:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=knowledge_off_detail()
        )
    return limits


async def _owned(
    db: AsyncSession, document_id: UUID, org: UUID, *, lock: bool = False
) -> KnowledgeDocument:
    stmt = select(KnowledgeDocument).where(
        KnowledgeDocument.id == document_id,
        KnowledgeDocument.organization_id == org,
    )
    if lock:
        # Keep the document alive until the assignment commits.
        stmt = stmt.with_for_update(read=True, key_share=True)
    doc = (await db.execute(stmt)).scalar_one_or_none()
    if doc is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND
        )
    return doc


async def _document_responses(
    db: AsyncSession, org: UUID, documents: list[KnowledgeDocument]
) -> list[KnowledgeDocumentResponse]:
    items = {doc.id: KnowledgeDocumentResponse.model_validate(doc) for doc in documents}
    if items:
        tags = await db.execute(
            select(
                KnowledgeDocumentTag.document_id,
                KnowledgeDocumentTag.type,
                KnowledgeTagValue.value,
            )
            .join(KnowledgeTagValue)
            .where(
                KnowledgeDocumentTag.organization_id == org,
                KnowledgeDocumentTag.document_id.in_(items),
            )
            .order_by(KnowledgeDocumentTag.type)
        )
        for document_id, tag_type, value in tags:
            items[document_id].tags.append(
                KnowledgeDocumentTagResponse(type=tag_type, value=value)
            )
    return list(items.values())


async def lock_upload(db: AsyncSession, *where) -> FileUpload | None:
    """The upload row matching ``where``, locked until commit, or None.

    A bounded wait on the upload's row only: the upload sweep may hold it
    while it deletes from storage; the request then answers 503 at once
    instead of holding the workspace's knowledge lock that long."""
    await db.execute(text("SET LOCAL lock_timeout = '5s'"))
    try:
        upload = (
            await db.execute(select(FileUpload).where(*where).with_for_update())
        ).scalar_one_or_none()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="this upload is busy; try again in a few seconds",
            headers={"Retry-After": "5"},
        ) from exc
    await db.execute(text("SET LOCAL lock_timeout TO DEFAULT"))
    return upload


async def ensure_room(
    db: AsyncSession, org: UUID, limits: OrganizationKnowledge, size_bytes: int
) -> int:
    """Refuse a new file of ``size_bytes`` the workspace has no room for;
    returns its file limit. 413 over the file limit; 409 when it holds its
    limit of documents, its plan's storage, or Hail's knowledge storage is full. The one place
    for every limit a new document is checked against: ``add_document``
    and ``POST /knowledge/uploads``. Under the workspace's knowledge lock."""
    limit = min(KNOWLEDGE_MAX_FILE_BYTES, limits.max_file_bytes)
    if size_bytes > limit:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"the file is larger than {limit} bytes",
        )
    held = (
        await db.execute(
            select(func.count())
            .select_from(KnowledgeDocument)
            .where(KnowledgeDocument.organization_id == org)
        )
    ).scalar_one()
    if held >= limits.max_documents:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=documents_full_detail(limits),
        )
    if await storage_full(db):
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=STORAGE_FULL
        )
    if await workspace_full(db, limits, adding=size_bytes):
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=WORKSPACE_FULL
        )
    return limit


async def add_document(
    db: AsyncSession,
    principal: Principal,
    upload: FileUpload,
    limits: OrganizationKnowledge,
    name: str | None,
) -> KnowledgeDocumentResponse:
    """Turn a stored upload into a document and commit. XLSX is ready to
    open. Other formats start pending for the ingest worker to read.
    The caller holds the workspace's knowledge lock and the upload's row
    lock. 409 when the upload is already a document, the
    workspace holds its limit of documents, or storage is full; 413 over
    the file limit. Used by ``POST /knowledge/documents`` and by a direct
    upload's ``/complete`` (``knowledge_uploads``)."""
    org = principal.organization_id
    if upload.first_used_at is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="this upload is already a knowledge document",
        )
    await ensure_room(db, org, limits, upload.size_bytes or 0)
    doc = KnowledgeDocument(
        organization_id=org,
        file_upload_id=upload.id,
        name=name or upload.filename,
        content_type=upload.content_type,
        size_bytes=upload.size_bytes or 0,
        status="ready" if upload.content_type == XLSX_TYPE else "pending",
    )
    upload.first_used_at = func.now()
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=org,
        api_key_id=principal.api_key_id,
        action="knowledge_document.create",
        resource_type="knowledge_document",
        resource_id=doc.id,
        payload={"content_type": doc.content_type, "size_bytes": doc.size_bytes},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return KnowledgeDocumentResponse.model_validate(doc)


@router.post(
    "/documents",
    response_model=KnowledgeDocumentResponse,
    status_code=http_status.HTTP_201_CREATED,
    operation_id="create_knowledge_document",
    responses={
        **_OFF,
        404: {"description": "No stored `knowledge_document` upload with this id."},
        409: {
            "description": (
                "The upload is already a document, the workspace holds its "
                "limit of documents, or Hail's knowledge storage is full."
            )
        },
        413: {"description": "The file is larger than the workspace's file limit."},
        503: {
            "description": (
                "Another request or the upload sweep holds this upload; try "
                "again in a few seconds."
            )
        },
    },
)
async def create_knowledge_document(
    body: KnowledgeDocumentCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KnowledgeDocumentResponse:
    """Add an uploaded file to the knowledge base.

    Send the bytes using a `knowledge_document` upload (`POST /v1/uploads`)
    before calling this endpoint. XLSX is immediately `ready` for viewing
    and downloading and has zero searchable pieces. Hail indexes PDFs
    with text, DOCX, TXT, Markdown and CSV (one piece per row) in the
    background. Poll `GET /v1/knowledge/documents/{id}` until `status`
    is `ready` or `failed` (`error` says why).
    """
    org = principal.organization_id
    await knowledge_lock(db, org)
    limits = await knowledge_on(db, org)
    upload = await lock_upload(
        db,
        FileUpload.id == body.upload_id,
        FileUpload.organization_id == org,
        FileUpload.purpose == "knowledge_document",
        FileUpload.uploaded_at.is_not(None),
    )
    if upload is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="no stored knowledge_document upload with this id",
        )
    return await add_document(db, principal, upload, limits, body.name)


@router.get(
    "/documents",
    response_model=KnowledgeDocumentListResponse,
    operation_id="list_knowledge_documents",
)
async def list_knowledge_documents(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT),
) -> KnowledgeDocumentListResponse:
    """List the workspace's knowledge documents, newest first. Works while
    the knowledge base is off too, so a workspace can see and remove its
    files."""
    rows, next_cursor = await fetch_cursor_page(
        db,
        select(KnowledgeDocument).where(
            KnowledgeDocument.organization_id == principal.organization_id
        ),
        KnowledgeDocument.created_at,
        KnowledgeDocument.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )
    return KnowledgeDocumentListResponse(
        items=await _document_responses(db, principal.organization_id, rows),
        next_cursor=next_cursor,
    )


@router.get(
    "/documents/{document_id}",
    response_model=KnowledgeDocumentResponse,
    operation_id="get_knowledge_document",
    responses={404: {"description": "No such document in this workspace."}},
)
async def get_knowledge_document(
    document_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KnowledgeDocumentResponse:
    """One knowledge document and its reading status. Works while the
    knowledge base is off too."""
    org = principal.organization_id
    doc = await _owned(db, document_id, org)
    (response,) = await _document_responses(db, org, [doc])
    return response


@router.get(
    "/documents/{document_id}/file",
    operation_id="get_knowledge_document_file",
    response_class=RedirectResponse,
    status_code=http_status.HTTP_302_FOUND,
    responses={
        302: {
            "description": "Redirect to the original file. The URL expires in 5 minutes.",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri"}},
                "Cache-Control": {"schema": {"type": "string", "example": "no-store"}},
            },
        },
        404: {"description": "No stored file for this document in this workspace."},
        503: {"description": "Original file storage is unavailable."},
    },
)
async def get_knowledge_document_file(
    document_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Open a document's original file. PDFs open inline. Other files download."""
    org = principal.organization_id
    stored = (
        await db.execute(
            select(FileUpload.s3_key, FileUpload.filename, FileUpload.content_type)
            .select_from(KnowledgeDocument)
            .join(FileUpload, FileUpload.id == KnowledgeDocument.file_upload_id)
            .where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.organization_id == org,
                FileUpload.organization_id == org,
                FileUpload.purpose == "knowledge_document",
                FileUpload.uploaded_at.is_not(None),
            )
        )
    ).one_or_none()
    if stored is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND
        )
    key, filename, content_type = stored
    await db.rollback()
    if content_type not in KNOWLEDGE_FILE_TYPES:
        content_type = "application/octet-stream"
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    basename = "".join(c for c in basename if c.isprintable()).strip()
    filename = basename if basename not in {"", ".", ".."} else "document"
    disposition = "inline" if content_type == "application/pdf" else "attachment"
    url = None
    try:
        s3 = await run_in_threadpool(get_s3_mail_optional)
        if s3 is not None:
            url = await s3.presign_get(
                key,
                ttl_seconds=300,
                response_content_type=content_type,
                response_content_disposition=(
                    f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}"
                ),
                response_cache_control="no-store",
            )
    except Exception as exc:
        logger.warning(
            "knowledge: could not sign original file (%s)", type(exc).__name__
        )
    if url is None:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the original file is unavailable; try again",
        )
    return RedirectResponse(
        url=url,
        status_code=http_status.HTTP_302_FOUND,
        headers={"Cache-Control": "no-store"},
    )


@router.patch(
    "/documents/{document_id}/tags",
    response_model=KnowledgeDocumentResponse,
    operation_id="update_knowledge_document_tag",
    responses={
        403: {
            "description": "User credentials need workspace owner or admin access to edit tags."
        },
        404: {"description": "No such document in this workspace."},
    },
)
async def update_knowledge_document_tag(
    document_id: UUID,
    body: KnowledgeDocumentTagUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KnowledgeDocumentResponse:
    """Set or clear a document's tag without changing its other tags."""
    org = principal.organization_id
    is_staff = (
        principal.auth_kind == "jwt"
        and principal.console_session
        and principal.superadmin
    )
    if principal.auth_kind != "shared" and not is_staff:
        role = await organization_member_role(db, org, principal.user_id)
        if role not in ("owner", "admin"):
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="only workspace owners and admins can edit document tags",
            )
    await knowledge_lock(db, org)
    doc = await _owned(db, document_id, org, lock=True)
    value_key = None
    if body.value is not None:
        value_key = normalize("NFC", normalize("NFD", body.value).casefold())
        await db.execute(
            insert(KnowledgeTagValue)
            .values(
                organization_id=org,
                type=body.type,
                value_key=value_key,
                value=body.value,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    KnowledgeTagValue.organization_id,
                    KnowledgeTagValue.type,
                    KnowledgeTagValue.value_key,
                ]
            )
        )
    await db.execute(
        insert(KnowledgeDocumentTag)
        .values(
            organization_id=org,
            document_id=doc.id,
            type=body.type,
            value_key=value_key,
            is_manual=True,
        )
        .on_conflict_do_update(
            index_elements=[
                KnowledgeDocumentTag.organization_id,
                KnowledgeDocumentTag.document_id,
                KnowledgeDocumentTag.type,
            ],
            set_={"value_key": value_key, "is_manual": True},
        )
    )
    await prune_unused_tag_values(db, org)
    (response,) = await _document_responses(db, org, [doc])
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=org,
        api_key_id=principal.api_key_id,
        action="knowledge_document.tag.update",
        resource_type="knowledge_document",
        resource_id=document_id,
        payload={"type": body.type, "cleared": value_key is None},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return response


@router.delete(
    "/documents/{document_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    operation_id="delete_knowledge_document",
    responses={
        404: {"description": "No such document in this workspace."},
        503: {"description": "The file could not be deleted from storage; try again."},
    },
)
async def delete_knowledge_document(
    document_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> Response:
    """Delete a document: its file in storage, then its pieces. Agents stop
    using it for new calls and messages at once. Works while the knowledge
    base is off too, so a workspace can always remove its files."""
    org = principal.organization_id
    doc = await _owned(db, document_id, org)
    upload_id = doc.file_upload_id
    s3_key = (
        await db.execute(select(FileUpload.s3_key).where(FileUpload.id == upload_id))
    ).scalar_one_or_none()
    await db.rollback()
    if s3_key is not None and s3 is not None:
        try:
            await delete_upload_objects(s3, s3_key)
        except Exception as exc:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="the file could not be deleted from storage; try again",
            ) from exc
    # The upload row cascades to the document, its pieces and its tag assignments.
    await knowledge_lock(db, org)
    await db.execute(
        delete(FileUpload).where(
            FileUpload.id == upload_id, FileUpload.organization_id == org
        )
    )
    await prune_unused_tag_values(db, org)
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=org,
        api_key_id=principal.api_key_id,
        action="knowledge_document.delete",
        resource_type="knowledge_document",
        resource_id=document_id,
        payload={},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.post(
    "/search",
    response_model=KnowledgeSearchResponse,
    operation_id="search_knowledge",
    responses=_OFF,
)
async def search_knowledge(
    body: KnowledgeSearchRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KnowledgeSearchResponse:
    """Search the workspace's indexed content by meaning and by words,
    the same way its agents do. A multilingual model matches across
    languages. Keyword search matches IDs and part numbers across spacing
    and dashes. Returns the best pieces after merging the ranks."""
    org = principal.organization_id
    await knowledge_on(db, org)
    vector = None
    embedder = get_embedder()
    if embedder is not None:
        try:
            vector = await embedder.embed_query(body.query)
        except Exception as exc:
            # Any failure: keyword search alone, never a 500.
            logger.warning(
                "knowledge search: embedding API failed (%s)",
                exc if isinstance(exc, EmbeddingUnavailable) else type(exc).__name__,
            )
    hits = await search_pieces(
        db,
        org,
        body.query,
        vector,
        body.limit,
        model=embedder.model if embedder is not None else None,
    )
    return KnowledgeSearchResponse(
        results=[
            KnowledgeSearchResult(
                document_id=h.piece.document_id,
                document_name=h.piece.document_name,
                text=h.piece.text,
                page=h.piece.page,
                row=h.piece.csv_row,
                score=round(h.score, 6),
            )
            for h in hits
        ]
    )


__all__ = ["add_document", "ensure_room", "knowledge_on", "lock_upload", "router"]
