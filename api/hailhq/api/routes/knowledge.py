"""The knowledge base: documents an organization's agents answer from.

Add a file with an upload link (``POST /uploads`` with purpose
``knowledge_document``, then the PUT), then ``POST /knowledge/documents``
with its id. The ingest worker (``hailhq.core.knowledge.ingest``) reads
every file in the background: ``pending``, ``processing``, then ``ready``
or ``failed``. ``DELETE`` removes the file and its pieces.
``POST /knowledge/search`` returns the pieces a text or email agent reads
for the query (``hailhq.core.knowledge.passages``).

Searching needs the workspace's knowledge base (a plan on Hail's cloud; on
a self-hosted Hail, the operator turns it on): until then it answers 403
(``knowledge_off_detail``). Adding works before that: the document is
``held`` (stored, not read) under the smallest plan's limits
(``access.upload_limits``) until the knowledge base is on, then the ingest
worker reads it. Documents can be opened, tagged and removed either way. A document has tags of two
types, ``brand`` and ``serial_id``, with any number of values of each
(``hailhq.core.knowledge.tags``). The workspace's document limit
and Hail's global storage cap are checked under the workspace's knowledge
lock, so two requests never both take the last slot. Every query filters
on the caller's organization.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from botocore.exceptions import ClientError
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
from hailhq.core.db import background_context, get_session, session_scope
from hailhq.core.file_uploads import (
    KNOWLEDGE_FILE_TYPES,
    delete_upload_objects,
)
from hailhq.core.files_cdn import sign_file_url
from hailhq.core.isolated_process import LARGE_FILE_BYTES, large_file_slot
from hailhq.core.knowledge.access import (
    STORAGE_FULL,
    WORKSPACE_FULL,
    documents_full_detail,
    file_limit,
    knowledge_limits,
    knowledge_lock,
    knowledge_off_detail,
    largest_file,
    prune_unused_tag_values,
    storage_full,
    upload_limits,
    workspace_full,
)
from hailhq.core.knowledge.ingest import (
    FileRefused,
    PartsNotMade,
    ReadTooSlow,
    cut_file,
    read_stored_file,
)
from hailhq.core.knowledge.passages import CodeSearch, reply_pieces
from hailhq.core.knowledge.tagger import (
    DAILY_TAG_CALLS,
    WORKER_RESERVE,
    find_and_write_tags,
    reserve_tag_calls,
    tag_calls_left,
    tagging_configured,
)
from hailhq.core.knowledge.tags import TagType, check_tag_value, tag_key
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
    KnowledgeTagFindResponse,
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
_TAG_EDITORS = {
    403: {
        "description": "User credentials need workspace owner or admin access to edit tags."
    }
}
# Whole-file tag searches running in this process, by document, and their
# tasks (kept so they are not garbage collected while they run).
_finding: set[UUID] = set()
_find_tasks: set[asyncio.Task] = set()


class _Busy(Exception):
    """Another file is being read again for too long."""


# A request waits at most this long for its turn to read the file again.
_DECODE_WAIT_S = 30.0
# One file read again at a time per event loop (tests run several loops).
_decode_slots: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _tags_today() -> HTTPException:
    """A new error each time: a shared one would keep every request's frame
    in its traceback."""
    return HTTPException(
        status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Hail has searched as many files as it can today; try again tomorrow",
    )


_DEFAULT_LIMIT = 50
_MAX_LIMIT = 100
# Rows per INSERT: far under Postgres' 32,767 query parameters at a few
# columns per row.
_INSERT_ROWS = 1000
# How long a link to an original file works.
_FILE_URL_TTL_SECONDS = 300


async def knowledge_on(db: AsyncSession, org: UUID) -> OrganizationKnowledge:
    """The workspace's knowledge limits; 403 when the knowledge base is off."""
    limits = await knowledge_limits(db, org)
    if limits is None:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=knowledge_off_detail()
        )
    return limits


async def _require_tag_editor(db: AsyncSession, principal: Principal) -> None:
    """403 unless the caller may edit tags: a workspace owner or admin, the
    self-hosted shared key, or Hail staff in the console."""
    is_staff = (
        principal.auth_kind == "jwt"
        and principal.console_session
        and principal.superadmin
    )
    if principal.auth_kind != "shared" and not is_staff:
        role = await organization_member_role(
            db, principal.organization_id, principal.user_id
        )
        if role not in ("owner", "admin"):
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="only workspace owners and admins can edit document tags",
            )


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
                KnowledgeDocumentTag.is_manual,
            )
            .join(KnowledgeTagValue)
            .where(
                KnowledgeDocumentTag.organization_id == org,
                KnowledgeDocumentTag.document_id.in_(items),
            )
            .order_by(
                KnowledgeDocumentTag.type,
                KnowledgeTagValue.value,
                KnowledgeDocumentTag.value_key,
            )
        )
        for document_id, tag_type, value, is_manual in tags:
            items[document_id].tags.append(
                KnowledgeDocumentTagResponse(
                    type=tag_type,
                    value=value,
                    source="manual" if is_manual else "auto",
                )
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
    db: AsyncSession,
    org: UUID,
    limits: OrganizationKnowledge,
    size_bytes: int,
    content_type: str,
) -> int:
    """Refuse a new file of ``size_bytes`` the workspace has no room for;
    returns its file limit. 413 over the file limit; 409 when it holds its
    limit of documents, its plan's storage, or Hail's knowledge storage is full. The one place
    for every limit a new document is checked against: ``add_document``
    and ``POST /knowledge/uploads``. Under the workspace's knowledge lock."""
    limit = largest_file(limits, content_type)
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
    return file_limit(limits, content_type)


async def add_document(
    db: AsyncSession,
    principal: Principal,
    upload: FileUpload,
    limits: OrganizationKnowledge,
    name: str | None,
) -> KnowledgeDocumentResponse:
    """Turn a stored upload into a document and commit. Every format
    starts pending for the ingest worker to read, or held.
    The caller holds the workspace's knowledge lock and the upload's row
    lock. 409 when the upload is already a document, the
    workspace holds its limit of documents, or storage is full; 413 over
    the file limit. Used by ``POST /knowledge/documents`` and by a direct
    upload's ``/complete`` (``knowledge_uploads``). ``held`` while the
    workspace has no knowledge base (``limits`` are then
    ``access.held_limits``)."""
    org = principal.organization_id
    if upload.first_used_at is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="this upload is already a knowledge document",
        )
    await ensure_room(db, org, limits, upload.size_bytes or 0, upload.content_type)
    held = await knowledge_limits(db, org) is None
    doc = KnowledgeDocument(
        organization_id=org,
        file_upload_id=upload.id,
        name=name or upload.filename,
        content_type=upload.content_type,
        size_bytes=upload.size_bytes or 0,
        status="held" if held else "pending",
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
    before calling this endpoint. Hail reads PDFs with text, DOCX, TXT,
    Markdown, CSV and XLSX in the background (a table is cut into pieces
    of up to 25 rows, each with its column names). Poll
    `GET /v1/knowledge/documents/{id}` until `status` is `ready` or
    `failed` (`error` says why).

    A workspace without the knowledge base can add documents too: they are
    `held`, and Hail reads them once the knowledge base is on (on Hail's
    cloud, with the Pro, Business or Enterprise plan).
    """
    org = principal.organization_id
    await knowledge_lock(db, org)
    limits = await upload_limits(db, org)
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
    tag_type: TagType | None = Query(
        default=None,
        description="Only documents with this tag. Send it with `tag_value`.",
    ),
    tag_value: str | None = Query(
        default=None,
        min_length=1,
        max_length=255,
        description=(
            "The tag's value, for example `Northgate Solar` or `NX-3600`. "
            "Matches any spelling of it: a brand regardless of case, a "
            "serial ID regardless of case, spaces and separators."
        ),
    ),
) -> KnowledgeDocumentListResponse:
    """List the workspace's knowledge documents, newest first. Works while
    the knowledge base is off too, so a workspace can see its held files
    and remove any file.

    Send `tag_type` and `tag_value` to list only the documents with that tag."""
    org = principal.organization_id
    query = select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org)
    if (tag_type is None) != (tag_value is None):
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="send tag_type and tag_value together",
        )
    if tag_type is not None and tag_value is not None:
        try:
            key = tag_key(tag_type, check_tag_value(tag_type, tag_value))
        except ValueError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        query = query.where(
            select(KnowledgeDocumentTag.id)
            .where(
                KnowledgeDocumentTag.organization_id == org,
                KnowledgeDocumentTag.document_id == KnowledgeDocument.id,
                KnowledgeDocumentTag.type == tag_type,
                KnowledgeDocumentTag.value_key == key,
            )
            .exists()
        )
    rows, next_cursor = await fetch_cursor_page(
        db,
        query,
        KnowledgeDocument.created_at,
        KnowledgeDocument.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )
    return KnowledgeDocumentListResponse(
        items=await _document_responses(db, org, rows),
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
    disposition = f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}"
    url = None
    try:
        url = sign_file_url(
            key,
            ttl_seconds=_FILE_URL_TTL_SECONDS,
            response_content_type=content_type,
            response_content_disposition=disposition,
        )
    except Exception as exc:
        logger.warning(
            "knowledge: could not sign a CloudFront link, using S3 (%s)",
            type(exc).__name__,
        )
    if url is None:
        try:
            s3 = await run_in_threadpool(get_s3_mail_optional)
            if s3 is not None:
                url = await s3.presign_get(
                    key,
                    ttl_seconds=_FILE_URL_TTL_SECONDS,
                    response_content_type=content_type,
                    response_content_disposition=disposition,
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
        **_TAG_EDITORS,
        404: {"description": "No such document in this workspace."},
    },
)
async def update_knowledge_document_tag(
    document_id: UUID,
    body: KnowledgeDocumentTagUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KnowledgeDocumentResponse:
    """Set every value of one tag type on a document, without changing its
    other types. An empty list clears the type.

    From then on Hail never changes that type on this document by itself."""
    org = principal.organization_id
    await _require_tag_editor(db, principal)
    values = body.tag_values()
    await knowledge_lock(db, org)
    doc = await _owned(db, document_id, org, lock=True)
    for start in range(0, len(values), _INSERT_ROWS):
        await db.execute(
            insert(KnowledgeTagValue)
            .values(
                [
                    {
                        "organization_id": org,
                        "type": body.type,
                        "value_key": key,
                        "value": value,
                    }
                    for key, value in values[start : start + _INSERT_ROWS]
                ]
            )
            .on_conflict_do_nothing(
                index_elements=[
                    KnowledgeTagValue.organization_id,
                    KnowledgeTagValue.type,
                    KnowledgeTagValue.value_key,
                ]
            )
        )
    # A person's list replaces every row of this type, automatic or not.
    await db.execute(
        delete(KnowledgeDocumentTag).where(
            KnowledgeDocumentTag.organization_id == org,
            KnowledgeDocumentTag.document_id == doc.id,
            KnowledgeDocumentTag.type == body.type,
        )
    )
    # No values: one cleared row, so the type stays empty.
    rows = [
        {
            "organization_id": org,
            "document_id": doc.id,
            "type": body.type,
            "value_key": key,
            "is_manual": True,
        }
        for key in ([key for key, _ in values] or [None])
    ]
    for start in range(0, len(rows), _INSERT_ROWS):
        await db.execute(
            insert(KnowledgeDocumentTag).values(rows[start : start + _INSERT_ROWS])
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
        payload={"type": body.type, "cleared": not values, "count": len(values)},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return response


async def _find_in_background(
    org: UUID, document_id: UUID, parts: list[str], reserved: list[UUID]
) -> None:
    try:
        await find_and_write_tags(
            session_scope, org, document_id, parts, reserved, keep=WORKER_RESERVE
        )
    except asyncio.CancelledError:
        # A restart while it reads: the calls already sent stay counted,
        # the others are given back, and no tags change.
        logger.warning(
            "knowledge: whole-file tags for document %s stopped by a restart",
            document_id,
        )
        raise
    except Exception as exc:
        logger.warning(
            "knowledge: whole-file tags for document %s failed (%s)",
            document_id,
            type(exc).__name__,
        )
    finally:
        _finding.discard(document_id)


@router.post(
    "/documents/{document_id}/tags/find",
    response_model=KnowledgeTagFindResponse,
    status_code=http_status.HTTP_202_ACCEPTED,
    operation_id="find_knowledge_document_tags",
    responses={
        403: {
            "description": (
                "User credentials need workspace owner or admin access, or the "
                "knowledge base is not turned on for this workspace."
            )
        },
        404: {"description": "No such document in this workspace."},
        409: {
            "description": (
                "The file is not ready yet, has no text, is too large to read "
                "in full, its stored file is gone, both tag types were set by "
                "hand, or Hail is already reading it."
            )
        },
        429: {"description": "Hail has searched as many files as it can today."},
        503: {"description": "Finding tags is not available right now; try again."},
    },
)
async def find_knowledge_document_tags(
    document_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> KnowledgeTagFindResponse:
    """Find tags in the whole file: Hail reads every part of the document,
    not only its start, and replaces its automatic tags with what it finds.

    For very large files, such as spreadsheets with codes all the way to
    the end. Types a person set on the document stay as they are. A column
    with a different value on almost every row (such as unit serial
    numbers) still gives no tags. Hail reads in the background: poll
    `GET /v1/knowledge/documents/{id}`."""
    org = principal.organization_id
    await _require_tag_editor(db, principal)
    await knowledge_on(db, org)
    unavailable = HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="finding tags is not available right now; try again later",
    )
    too_large = HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail=(
            "this file is too large to read in full; its automatic "
            "tags come from its first pages"
        ),
    )
    if not tagging_configured() or s3 is None:
        raise unavailable
    stored = (
        await db.execute(
            select(
                KnowledgeDocument.name,
                KnowledgeDocument.status,
                FileUpload.s3_key,
                FileUpload.size_bytes,
                FileUpload.content_type,
            )
            .join(FileUpload, FileUpload.id == KnowledgeDocument.file_upload_id)
            .where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.organization_id == org,
            )
        )
    ).one_or_none()
    await db.rollback()
    if stored is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND
        )
    if stored.status != "ready":
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="the file is not ready; wait until Hail has read it",
        )
    manual = set(
        (
            await db.execute(
                select(KnowledgeDocumentTag.type)
                .distinct()
                .where(
                    KnowledgeDocumentTag.organization_id == org,
                    KnowledgeDocumentTag.document_id == document_id,
                    KnowledgeDocumentTag.is_manual,
                )
            )
        ).scalars()
    )
    room = await tag_calls_left(db, org)
    await db.rollback()
    if manual >= {"brand", "serial_id"}:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "this file's brands and serial IDs were set by hand, so there "
                "is nothing to find; change them with PATCH .../tags"
            ),
        )
    if room <= WORKER_RESERVE:
        raise _tags_today()
    if document_id in _finding:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Hail is already reading this file; check its tags in a few minutes",
        )
    # Marked at once: a second request for the file is refused while this
    # one reads it.
    _finding.add(document_id)
    started = False
    try:
        try:
            # One file read again at a time per process: the server has
            # little memory, and live calls run beside it.
            loop = asyncio.get_running_loop()
            slot = _decode_slots.setdefault(loop, asyncio.Semaphore(1))
            # A large file takes longer, and has a slot of its own below: the
            # other files do not wait for it.
            if stored.size_bytes > LARGE_FILE_BYTES:
                slot = asyncio.Semaphore(1)
            try:
                await asyncio.wait_for(slot.acquire(), timeout=_DECODE_WAIT_S)
            except TimeoutError as exc:
                raise _Busy from exc
            try:
                # The worker may be reading a large file now.
                async with large_file_slot(stored.size_bytes, _DECODE_WAIT_S):
                    try:
                        async with read_stored_file(
                            s3,
                            stored.s3_key,
                            stored.size_bytes,
                            stored.content_type,
                        ) as decoded:
                            cut = await cut_file(
                                decoded,
                                name=stored.name,
                                tags="full",
                                max_parts=DAILY_TAG_CALLS - WORKER_RESERVE,
                                wait_s=_DECODE_WAIT_S,
                            )
                    except ClientError as exc:
                        code = str(exc.response.get("Error", {}).get("Code", ""))
                        if code in {"NoSuchKey", "404", "NotFound"}:
                            raise FileRefused("gone") from exc
                        raise
                    except ValueError as exc:
                        raise FileRefused("size") from exc
            finally:
                slot.release()
        except (_Busy, TimeoutError) as exc:
            raise unavailable from exc
        except FileRefused as exc:
            if isinstance(exc, ReadTooSlow):
                # Read once already at upload: a slow read now is load.
                raise unavailable from exc
            if isinstance(exc, PartsNotMade):
                # Read fine; only its size stops a search of all of it.
                raise too_large from exc
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="the stored file could not be read",
            ) from exc
        except Exception as exc:
            logger.warning(
                "knowledge: whole-file tags for document %s: file not read (%s)",
                document_id,
                type(exc).__name__,
            )
            raise unavailable from exc
        if not cut.part_count:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="the file has no text, so there are no tags in it",
            )
        parts = cut.parts
        if not parts:
            raise too_large
        async with session_scope() as counter:
            reserved = await reserve_tag_calls(
                counter, org, document_id, len(parts), keep=WORKER_RESERVE
            )
        if reserved is None:
            raise _tags_today()
        task = asyncio.create_task(
            _find_in_background(org, document_id, parts, reserved),
            name=f"knowledge-tags-{document_id}",
            context=background_context(),
        )
        started = True
    finally:
        if not started:
            _finding.discard(document_id)
    _find_tasks.add(task)
    task.add_done_callback(_find_tasks.discard)
    actor_user_id, actor_kind = actor_of(principal)
    try:
        await write_audit_log(
            organization_id=org,
            api_key_id=principal.api_key_id,
            action="knowledge_document.tag.find",
            resource_type="knowledge_document",
            resource_id=document_id,
            payload={"parts": len(parts)},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
    except Exception as exc:
        # The search already runs: the answer stays 202.
        logger.warning(
            "knowledge: audit log for whole-file tags of %s failed (%s)",
            document_id,
            type(exc).__name__,
        )
    return KnowledgeTagFindResponse(document_id=document_id, parts=len(parts))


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
    using it for new calls and messages at once.

    Works while the knowledge base is off too, so a workspace can always remove
    its files."""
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
    """Search the workspace's files and get the pieces an agent would read.

    The same search a text or email agent runs for a message: by meaning
    (a question in one language finds a document in another) and by words
    (part numbers match across spacing and dashes). The best pieces that
    hold a product code the query names, or the code it most likely meant,
    come first, and the best hit comes with the text around it. A filler
    query ("okay, thanks") gets no pieces, as an agent searches none.
    Calls rank the same way in memory, so a call can order a few pieces
    differently."""
    org = principal.organization_id
    await knowledge_on(db, org)
    # reply_pieces opens its own sessions (several at once): give this
    # request's connection back first, so concurrent searches never wait on
    # each other's held slots.
    await db.close()
    found = await reply_pieces(org, body.query, codes=CodeSearch(org), limit=body.limit)
    hits = found[1] if found else []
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
