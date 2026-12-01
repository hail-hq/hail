"""One-time upload links: send a file from a shell that has no Hail key.

POST /uploads (signed in) makes a link. PUT /uploads/{id}?token=... (no
Authorization header) sends the raw bytes to it, once, within 15 minutes.
The token is the only credential for the PUT; only its sha256 is stored,
and it is never logged (``url.full`` loses its query in telemetry, see
``hailhq.core.telemetry``; the access log redacts it, see main.py).

What the file is for decides where it goes and how big it may be: an
``email_attachment`` is stored like ``POST /email-attachments`` and its id
works in ``POST /emails`` ``attachment_ids``; a ``verification_document``
must be a JPEG, PNG or PDF of at most 10 MB and its id works as the
``upload.<slot>`` part of ``POST /verifications`` and its ``/check``; an
``sms_evidence`` file follows the rules of ``POST /verifications/sms/evidence``
(PNG, JPEG or PDF read from its first bytes, 10 MB, 100 files per
organization, a public https API URL) and the PUT returns its public
``url``. The PUT that stores evidence deletes the link's row: evidence files
have no table (``hailhq.core.file_uploads``).

A body over the limit is 413 (a raw PUT, so the HTTP status for a body too
large; ``POST /email-attachments`` keeps its 422).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from hailhq.api.deps import Principal, get_current_principal, get_s3_mail_optional
from hailhq.api.errors import unprocessable
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.routes.sms_evidence import (
    WRONG_TYPE,
    ensure_evidence_room,
    evidence_unavailable,
    forget_evidence,
    keep_evidence,
)
from hailhq.core.config import settings
from hailhq.core.db import get_session, key_lock
from hailhq.core.file_uploads import (
    EVIDENCE_PURPOSE,
    KNOWLEDGE_MAX_FILE_BYTES,
    LINK_SWEEP_GRACE,
    LINK_TTL,
    MAX_PENDING_LINKS,
    XLSX_TYPE,
    hash_token,
    matches_declared_type,
    max_bytes,
    new_token,
    object_key,
    object_prefix,
)
from hailhq.core.knowledge.access import (
    STORAGE_FULL,
    WORKSPACE_FULL,
    knowledge_limits,
    knowledge_lock,
    knowledge_off_detail,
    storage_full,
    workspace_full,
)
from hailhq.core.models import FileUpload
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.schemas import (
    FileUploadCreate,
    FileUploadLinkResponse,
    FileUploadResponse,
)
from hailhq.core.sms_evidence import (
    evidence_key,
    evidence_url,
    new_evidence_token,
    public_evidence_base,
    sniff_evidence_type,
)
from hailhq.core.urls import join_url
from sqlalchemy import Row, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(
    prefix="/uploads",
    tags=["uploads"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

# The PUT has no bearer, so the general limit keys it on the caller's IP.
# In prod the API reads that IP from Caddy's X-Forwarded-For
# (docker-compose.prod.yml), so each caller gets its own bucket.

logger = logging.getLogger(__name__)

_NOT_FOUND = (
    "upload link not found, already used, or past its time; make a new link "
    "if your file is not stored"
)
# A PUT whose body arrived by the expiry may finish storing this much later.
_STORE_GRACE_MINUTES = int(LINK_SWEEP_GRACE.total_seconds() // 60)
# Body reads one process runs at once. Each can buffer up to the purpose's
# size limit (25 MB for an email attachment), so this caps that memory.
# Over the cap a PUT answers 503 at once; nothing waits in a queue.
MAX_CONCURRENT_BODY_READS = 8
_reads_total = 0
# Body reads one organization runs at once in this process, so one tenant's
# slow uploads cannot hold every slot above.
MAX_BODY_READS_PER_ORG = 2
_org_reads: dict[UUID, int] = {}
# The longest one body read may take. Never past the link's expiry either.
MAX_BODY_READ_SECONDS = 600.0
_UNAVAILABLE = "file uploads are not configured on this server"

_PENDING_CAP_RESPONSES = merge_rate_limited_responses(
    GENERAL_RATE_LIMITED_RESPONSES,
    {
        429: {
            "description": (
                f"Or: the organization already holds {MAX_PENDING_LINKS} "
                "unused, unexpired upload links. Use or let some expire."
            )
        }
    },
)


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=_UNAVAILABLE
    )


def _not_found() -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


def _busy() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="too many uploads at once; try again in a few seconds",
        headers={"Retry-After": "5"},
    )


def _expired() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_410_GONE,
        detail="upload link expired; make a new one with POST /v1/uploads",
    )


def _too_large(limit: int) -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_413_CONTENT_TOO_LARGE,
        detail=f"file is larger than {limit} bytes",
    )


@router.post(
    "",
    response_model=FileUploadLinkResponse,
    status_code=http_status.HTTP_201_CREATED,
    operation_id="create_file_upload",
    responses={
        **_PENDING_CAP_RESPONSES,
        403: {
            "description": (
                "A `knowledge_document` while the knowledge base is not turned "
                "on for this workspace."
            )
        },
        409: {
            "description": (
                "An `sms_evidence` link for an organization that keeps 100 "
                "evidence files, the most allowed. Or a `knowledge_document` "
                "while Hail's knowledge storage is full."
            )
        },
        503: {
            "description": (
                "File uploads are not configured on this server. For "
                "`sms_evidence`, also when the server has no public https URL "
                "carrier reviewers can open, or when storage failed for a "
                "moment: try again."
            )
        },
    },
)
async def create_file_upload(
    body: FileUploadCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> FileUploadLinkResponse:
    """Make a one-time link to upload one file with a plain HTTP PUT.

    For callers whose shell has no Hail key (an agent using the MCP). Send
    the raw bytes to `upload_url` with `PUT` and no Authorization header,
    once, before `expires_at` (15 minutes):

    ```
    curl --silent --show-error --globoff --upload-file 'passport.jpg' '<upload_url>'
    ```

    The PUT answers with `size_bytes` and `sha256` of what was stored. An
    organization may hold at most 50 unused, unexpired links. A
    `knowledge_document` needs the knowledge base turned on for the
    workspace (403), and `max_bytes` is the workspace's file limit.

    For `sms_evidence` the PUT also answers with `url`, the public link for
    an `*_evidence_url` field of a US texting registration. It works like
    `POST /v1/verifications/sms/evidence`.
    """
    if s3 is None:
        raise _unavailable()
    org = principal.organization_id
    evidence = body.purpose == EVIDENCE_PURPOSE
    # Refused now, not after the agent sends 10 MB.
    if evidence:
        if public_evidence_base() is None:
            raise evidence_unavailable()
        # Before the lock: no storage call while it is held.
        await ensure_evidence_room(s3, org)
    limit = max_bytes(body.purpose)
    if body.purpose == "knowledge_document":
        limit = await _knowledge_file_limit(db, org)
    # Two links made at once must not both pass the cap. Not org_lock: that
    # one is held through SMS carrier calls.
    await key_lock(db, f"upload-links:{org}")
    pending = (
        await db.execute(
            select(func.count())
            .select_from(FileUpload)
            .where(
                FileUpload.organization_id == org,
                FileUpload.uploaded_at.is_(None),
                FileUpload.link_open(),
            )
        )
    ).scalar_one()
    if pending >= MAX_PENDING_LINKS:
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"too many unused upload links ({MAX_PENDING_LINKS}); use them "
                "or wait for them to expire"
            ),
        )
    token = new_token()
    upload_id = uuid4()
    row = FileUpload(
        id=upload_id,
        organization_id=org,
        purpose=body.purpose,
        filename=body.filename,
        content_type=body.content_type,
        s3_key=object_key(body.purpose, org, upload_id),
        token_hash=hash_token(token),
        # The database clock, like every other upload time.
        link_expires_at=func.statement_timestamp() + LINK_TTL,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    upload_url = (
        join_url(settings.hail_api_url, f"v1/uploads/{row.id}")
        + "?"
        + urlencode({"token": token})
    )
    return FileUploadLinkResponse(
        id=row.id,
        purpose=row.purpose,
        upload_url=upload_url,
        method="PUT",
        content_type=row.content_type,
        max_bytes=limit,
        expires_at=row.link_expires_at,
    )


async def _knowledge_file_limit(db: AsyncSession, org: UUID) -> int:
    """The largest knowledge file the workspace may send: 403 when its
    knowledge base is off, 409 when Hail's knowledge storage is full. Under
    the workspace's knowledge lock, held until the caller commits."""
    await knowledge_lock(db, org)
    limits = await knowledge_limits(db, org)
    if limits is None:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail=knowledge_off_detail()
        )
    if await storage_full(db):
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=STORAGE_FULL
        )
    if await workspace_full(db, limits):
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=WORKSPACE_FULL
        )
    return min(KNOWLEDGE_MAX_FILE_BYTES, limits.max_file_bytes)


def _server_full() -> bool:
    return _reads_total >= MAX_CONCURRENT_BODY_READS


def _take_read(org: UUID) -> bool:
    """Count one more body read, for the process and for ``org``. False,
    counting nothing, when either cap is reached. Synchronous: no await
    between the check and the count."""
    global _reads_total
    if _server_full() or _org_reads.get(org, 0) >= MAX_BODY_READS_PER_ORG:
        return False
    _reads_total += 1
    _org_reads[org] = _org_reads.get(org, 0) + 1
    return True


def _drop_read(org: UUID) -> None:
    """Undo ``_take_read``; an org at zero has no entry."""
    global _reads_total
    _reads_total -= 1
    left = _org_reads.get(org, 0) - 1
    if left > 0:
        _org_reads[org] = left
    else:
        _org_reads.pop(org, None)


def _read_deadline(expires_at: datetime, now: datetime) -> float:
    """Seconds a body read may take: until the link expires, at most
    ``MAX_BODY_READ_SECONDS``."""
    return max(0.0, min(MAX_BODY_READ_SECONDS, (expires_at - now).total_seconds()))


async def _read_body(request: Request, limit: int) -> bytes:
    """The raw body, stopped as soon as it passes ``limit``."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > limit:
            raise _too_large(limit)
    return bytes(buf)


@router.put(
    "/{upload_id}",
    response_model=FileUploadResponse,
    operation_id="put_file_upload",
    responses={
        404: {
            "description": (
                "Unknown link, wrong token, or already used. Also when the "
                "file could not be stored at the end: another PUT used the "
                "link first, the link was removed, or storing ended more than "
                f"{_STORE_GRACE_MINUTES} minutes after the expiry. If your "
                "file is not stored, make a new link and send it again."
            )
        },
        408: {
            "description": (
                "The body did not arrive before the link expired, or within "
                f"{int(MAX_BODY_READ_SECONDS // 60)} minutes. The link is not "
                "used up."
            )
        },
        410: {
            "description": (
                "The link had expired when the PUT started. Make a new link."
            )
        },
        403: {
            "description": (
                "A `knowledge_document` link whose workspace no longer has the "
                "knowledge base turned on."
            )
        },
        409: {
            "description": (
                "An `sms_evidence` link for an organization that keeps 100 "
                "evidence files, the most allowed. Or a `knowledge_document` "
                "link while Hail's knowledge storage is full."
            )
        },
        413: {
            "description": (
                "The file is larger than the link's `max_bytes` (for a "
                "`knowledge_document`, the workspace's file limit now)."
            )
        },
        503: {
            "description": (
                "File uploads are not configured on this server, storage "
                "failed, or too many uploads are running, in all or for this "
                "organization (`Retry-After`). The link is not used up."
            )
        },
    },
    openapi_extra={
        "security": [],
        "requestBody": {
            "required": True,
            "description": (
                "The raw file bytes. The `Content-Type` header is ignored: "
                "the type given when the link was made is stored."
            ),
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        },
    },
)
async def put_file_upload(
    upload_id: UUID,
    request: Request,
    token: Annotated[
        str, Query(description="The token from `upload_url`. The only credential.")
    ],
    db: Annotated[AsyncSession, Depends(get_session)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
    background: BackgroundTasks,
) -> FileUploadResponse:
    """Send the file's bytes to an upload link. No Authorization header.

    Works once. A link already expired when the PUT starts is 410. The body
    must arrive before the link expires (and within 10 minutes), or 408.
    Storing it may end after the expiry, up to 15 minutes later. Unknown id,
    wrong token, a used link, and a file that could not be stored at the end
    are all 404 with one message: make a new link if the file is not
    stored. A second upload of the same file is harmless. For `sms_evidence`
    a lost answer cannot be read again: make a new link and send the file
    again. The file stored first stays, and counts toward the 100.
    Empty body: 422. A verification document or SMS evidence file whose
    first bytes are not the declared JPEG, PNG or PDF, or a knowledge
    document that does not match its declared PDF, DOCX, UTF-8 text or
    XLSX type: 422. Hail checks the package metadata for XLSX.

    For `sms_evidence` the answer also has `url`, the public link to put in
    an `*_evidence_url` field. An organization that already keeps 100
    evidence files gets 409.
    """
    if s3 is None:
        raise _unavailable()
    # A full server refuses before it touches the database.
    if _server_full():
        raise _busy()
    token_hash = hash_token(token)
    found = (
        await db.execute(
            select(
                FileUpload, FileUpload.link_open(), func.statement_timestamp()
            ).where(FileUpload.id == upload_id)
        )
    ).one_or_none()
    row, is_open, db_now = found if found is not None else (None, False, None)
    if (
        row is None
        or row.token_hash is None
        or not hmac.compare_digest(row.token_hash, token_hash)
    ):
        raise _not_found()
    if not is_open:
        raise _expired()
    org = row.organization_id
    limit = max_bytes(row.purpose)
    if row.purpose == "knowledge_document":
        # The workspace's limit now: it may have been lowered, or the
        # knowledge base turned off, since the link was made.
        limits = await knowledge_limits(db, org)
        if limits is None:
            await db.rollback()
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail=knowledge_off_detail(),
            )
        if await storage_full(db):
            await db.rollback()
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT, detail=STORAGE_FULL
            )
        if await workspace_full(db, limits):
            await db.rollback()
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT, detail=WORKSPACE_FULL
            )
        limit = min(limit, limits.max_file_bytes)
    link = {
        "organization_id": org,
        "expires": row.link_expires_at,
        "purpose": row.purpose,
        "content_type": row.content_type,
        "base_key": row.s3_key,
        "limit": limit,
    }
    # Nothing is held open while the body arrives.
    await db.rollback()

    # Each body read can hold up to the purpose's limit in memory, so this
    # process runs only a few at a time, and one organization only 2 of
    # them. That also bounds how many PUTs one link can have at once.
    if not _take_read(org):
        raise _busy()
    try:
        return await _store(
            db,
            s3,
            request,
            background,
            upload_id=upload_id,
            token_hash=token_hash,
            db_now=db_now,
            **link,
        )
    finally:
        _drop_read(org)


async def _store(
    db: AsyncSession,
    s3: S3MailClient,
    request: Request,
    background: BackgroundTasks,
    *,
    upload_id: UUID,
    db_now: datetime,
    token_hash: str,
    organization_id: UUID,
    expires: datetime,
    purpose: str,
    content_type: str,
    base_key: str,
    limit: int,
) -> FileUploadResponse:
    """Read the body, store it, then mark the link used in one atomic update.

    The link has no in-between state. Each PUT writes its own object key, so
    two PUTs to one link never overwrite each other. The update that marks
    the link used also points it at this PUT's key, and the winner then
    deletes any other attempt objects. If the update matches nothing, this
    PUT deletes its own object and answers 404. A failure before the update
    leaves the link usable; the link sweep removes what it left. Expiry is
    checked when the PUT starts (410) and again in the update (the store
    window), both on the database clock. SMS evidence has its own path
    (``_store_evidence``)."""
    base = None
    if purpose == EVIDENCE_PURPOSE:
        base = public_evidence_base()
        if base is None:
            raise evidence_unavailable()
        # Before the body read, so an account at the cap costs no upload.
        await ensure_evidence_room(s3, organization_id)
    try:
        # Both times from the database clock.
        async with asyncio.timeout(_read_deadline(expires, db_now)):
            payload = await _read_body(request, limit)
    except TimeoutError:
        raise HTTPException(
            status_code=http_status.HTTP_408_REQUEST_TIMEOUT,
            detail=(
                "the file did not arrive in time; the link still works "
                "until it expires"
            ),
        ) from None
    if not payload:
        raise unprocessable("the file is empty", loc=["body"])
    if purpose in (
        "verification_document",
        "knowledge_document",
    ):
        matches = (
            await asyncio.to_thread(matches_declared_type, payload, content_type)
            if content_type == XLSX_TYPE
            else matches_declared_type(payload, content_type)
        )
        if not matches:
            raise unprocessable(
                f"the file does not look like {content_type}", loc=["body"]
            )
    if base is not None:
        # The evidence route's own check: the file must start with the
        # signature, so the public link never serves another type.
        kind = sniff_evidence_type(payload)
        if kind is None:
            raise unprocessable(WRONG_TYPE, loc=["body"])
        if kind != content_type:
            raise unprocessable(
                f"the file does not look like {content_type}", loc=["body"]
            )
        return await _store_evidence(
            db,
            s3,
            upload_id=upload_id,
            token_hash=token_hash,
            organization_id=organization_id,
            base=base,
            payload=payload,
            content_type=content_type,
        )

    key = f"{base_key}.{uuid4().hex}"
    stored = await _write_and_mark(
        db, s3, upload_id, token_hash, key, payload, content_type
    )
    if stored is None:
        # Nothing references this PUT's object: remove it.
        try:
            await s3.delete(key)
        except Exception:
            logger.warning(
                "upload %s: could not delete an unused object", upload_id, exc_info=True
            )
        raise _not_found()
    # Objects of earlier PUTs to this link that were cut off after their S3
    # write. Usually none. After the response, so no read slot waits on it.
    background.add_task(_delete_earlier_attempts, s3, upload_id, key)
    return FileUploadResponse.model_validate(stored)


async def _write_and_mark(
    db: AsyncSession,
    s3: S3MailClient,
    upload_id: UUID,
    token_hash: str,
    key: str,
    payload: bytes,
    content_type: str,
) -> Row | None:
    """Write this PUT's object, then mark the link used and point it there.
    None when the link is used, gone, or past the store window."""
    # Hashing 25 MB takes a while: off the event loop.
    digest = (await asyncio.to_thread(hashlib.sha256, payload)).hexdigest()
    try:
        await s3.put_attachment(key, payload, content_type)
    except Exception as exc:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="storage unavailable; try again",
        ) from exc

    # If this fails, the object stays: the row may point at it if the commit
    # reached the database before the error. Otherwise the next PUT that
    # wins, or the link sweep, deletes it.
    # The store window is judged on the database clock, the same clock the
    # link sweep uses, so the two rules are exact opposites on any host.
    stored = (
        await db.execute(
            update(FileUpload)
            .where(
                FileUpload.id == upload_id,
                FileUpload.token_hash == token_hash,
                FileUpload.uploaded_at.is_(None),
                # The link sweep's rule, reversed: a row the sweep may take is
                # never marked used, so the two never overlap.
                FileUpload.link_storable(),
            )
            .values(
                token_hash=None,
                uploaded_at=func.statement_timestamp(),
                size_bytes=len(payload),
                sha256=digest,
                s3_key=key,
            )
            .returning(
                FileUpload.id,
                FileUpload.purpose,
                FileUpload.filename,
                FileUpload.content_type,
                FileUpload.size_bytes,
                FileUpload.sha256,
            )
        )
    ).one_or_none()
    await db.commit()
    return stored


async def _store_evidence(
    db: AsyncSession,
    s3: S3MailClient,
    *,
    upload_id: UUID,
    token_hash: str,
    organization_id: UUID,
    base: str,
    payload: bytes,
    content_type: str,
) -> FileUploadResponse:
    """Store an evidence file at its own new link, then use up the upload
    link by deleting its row.

    Each PUT writes its own ``sms-evidence/<org>/<token>``, so two PUTs to
    one link never overwrite each other. These keys do not share the link's
    prefix, so no sweep finds a leftover: every failure after the write,
    a cancelled request included, deletes this PUT's object itself. That
    includes a failed commit whose outcome is unknown: the caller then
    gets no link, so nobody could delete the file, and the 404 on a retry
    already says to make a new link. The row goes in the statement that
    uses the link, so no rule has to sweep used evidence links later."""
    token = new_evidence_token()
    key = evidence_key(organization_id, token)
    digest = (await asyncio.to_thread(hashlib.sha256, payload)).hexdigest()
    # 409 when the account went over the cap meanwhile, 503 when storage
    # fails. It takes its own file back on any failure.
    await keep_evidence(s3, organization_id, token, payload, content_type)
    try:
        used = (
            await db.execute(
                delete(FileUpload)
                .where(
                    FileUpload.id == upload_id,
                    FileUpload.token_hash == token_hash,
                    FileUpload.uploaded_at.is_(None),
                    FileUpload.link_storable(),
                )
                .returning(
                    FileUpload.id,
                    FileUpload.purpose,
                    FileUpload.filename,
                    FileUpload.content_type,
                )
            )
        ).one_or_none()
        if used is None:
            raise _not_found()
        await db.commit()
    except BaseException:
        await forget_evidence(s3, key)
        raise
    return FileUploadResponse(
        id=used.id,
        purpose=used.purpose,
        filename=used.filename,
        content_type=used.content_type,
        size_bytes=len(payload),
        sha256=digest,
        url=evidence_url(base, organization_id, token),
    )


async def _delete_earlier_attempts(s3: S3MailClient, upload_id: UUID, key: str) -> None:
    """Best effort: a failure only logs."""
    try:
        await s3.delete_prefix(object_prefix(key), keep=key)
    except Exception:
        logger.warning(
            "upload %s: could not delete earlier attempts", upload_id, exc_info=True
        )


__all__ = ["router"]
