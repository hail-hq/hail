"""The knowledge ingest worker and the SQL hybrid search, on a real
Postgres with pgvector."""

from __future__ import annotations

import ast
import asyncio
import builtins
import errno
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from botocore.exceptions import ClientError
from hailhq.core.config import settings
from hailhq.core.file_uploads import object_key
from hailhq.core.knowledge import access as access_module
from hailhq.core.knowledge import cut as cut_module
from hailhq.core.knowledge import decode as decode_module
from hailhq.core.knowledge import ingest as ingest_module
from hailhq.core.knowledge import search as search_module
from hailhq.core.knowledge import text as text_module
from hailhq.core.knowledge.access import (
    PLAN_END_GRACE,
    PLAN_END_PAYMENT_HOLD,
    PLAN_END_WINDOW,
    STORAGE_FULL,
    FolderSweepFailed,
    PlanEndDeleteFailed,
    agent_uses_knowledge,
    delete_ended_plan_knowledge,
    delete_org_knowledge,
    involves_database,
    knowledge_bytes,
    log_failure,
    short_cause,
)
from hailhq.core.knowledge.embed import EmbeddingUnavailable
from hailhq.core.knowledge.index import MemoryIndex, Piece
from hailhq.core.knowledge.ingest import MAX_ATTEMPTS, KnowledgeIngestWorker
from hailhq.core.knowledge.search import search_pieces, vector_literal
from hailhq.core.knowledge.text import terms
from hailhq.core.models import (
    Agent,
    FileUpload,
    KnowledgeDocument,
    KnowledgeDocumentTag,
    KnowledgePiece,
    KnowledgeTagValue,
    OrganizationKnowledge,
    OrganizationPlan,
    OrgClosure,
    PlanAllowance,
)
from hailhq.core.testing.knowledge import (
    NORTHGATE_MANUAL,
    FakeEmbedder,
    add_document_row,
)
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError, StatementError


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False
        self.error_code: str | None = None
        self.delete_fails = False

    async def fetch_raw(self, key: str, *, max_bytes: int | None = None) -> bytes:
        # Like S3MailClient.fetch_raw: a ValueError past max_bytes.
        if self.fail:
            raise ConnectionError("bucket down")
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code}}, "GetObject")
        data = self.objects[key]
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("Object exceeds the storage read limit")
        return data

    async def fetch_file(self, key: str, path: str, *, size: int) -> None:
        data = await self.fetch_raw(key, max_bytes=size)
        if len(data) != size:
            raise ValueError("Object does not match the expected storage size")
        Path(path).write_bytes(data)

    async def delete_prefix(
        self, prefix: str, *, keep: str | None = None, keep_under=()
    ) -> int:
        if self.delete_fails:
            raise ConnectionError("bucket down")
        kept = tuple(keep_under)
        gone = [
            k
            for k in self.objects
            if k.startswith(prefix) and k != keep and not k.startswith(kept)
        ]
        for key in gone:
            del self.objects[key]
        return len(gone)


@pytest.fixture()
def s3() -> FakeS3:
    return FakeS3()


@pytest.fixture()
def fake() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture()
def one_row_pieces(monkeypatch):
    """Tables in one-row pieces, for tests that need several pieces. Cut in
    this process: the child does not see the patch."""
    real = ingest_module._run_child

    async def here(module, *args, size, stdin=b""):
        if module != "cut":
            return await real(module, *args, size=size, stdin=stdin)
        with cut_module.read_decoded(args[0]) as decoded:
            return cut_module.cut(decoded, cut_module.Job(**json.loads(stdin)))

    def turn_on() -> None:
        monkeypatch.setattr(text_module, "ROWS_PER_PIECE", 1)
        monkeypatch.setattr(ingest_module, "_run_child", here)

    return turn_on


@pytest.fixture()
def worker(session_factory, s3, fake) -> KnowledgeIngestWorker:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    return KnowledgeIngestWorker(
        session_factory=scope, s3_factory=lambda: s3, embedder=lambda: fake
    )


async def pieces_of(session, org: uuid.UUID) -> list[KnowledgePiece]:
    session.expire_all()
    return list(
        (
            await session.execute(
                select(KnowledgePiece)
                .where(KnowledgePiece.organization_id == org)
                .order_by(KnowledgePiece.ordinal)
            )
        ).scalars()
    )


async def add_document(
    session,
    s3: FakeS3,
    org: uuid.UUID,
    data: bytes,
    content_type: str = "text/markdown",
    *,
    enable: bool = True,
    name: str = "manual.md",
) -> uuid.UUID:
    if enable and await session.get(OrganizationKnowledge, org) is None:
        session.add(OrganizationKnowledge(organization_id=org))
    upload_id = uuid.uuid4()
    key = object_key("knowledge_document", org, upload_id) + ".a1"
    s3.objects[key] = data
    session.add(
        FileUpload(
            id=upload_id,
            organization_id=org,
            purpose="knowledge_document",
            filename=name,
            content_type=content_type,
            s3_key=key,
            size_bytes=len(data),
            uploaded_at=datetime.now(timezone.utc),
        )
    )
    await session.flush()
    doc = KnowledgeDocument(
        organization_id=org,
        file_upload_id=upload_id,
        name=name,
        content_type=content_type,
        size_bytes=len(data),
    )
    session.add(doc)
    await session.commit()
    return doc.id


async def test_markdown_becomes_ready_pieces(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    assert await worker.tick() == 1
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready" and doc.error is None
    pieces = (
        (
            await async_session.execute(
                select(KnowledgePiece).where(KnowledgePiece.document_id == doc_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(pieces) == doc.piece_count >= 1
    # Half precision, unit length, with the model that made it.
    assert len(pieces[0].embedding) == 1536
    assert pieces[0].embedding_model == "fake-embedding"
    assert abs(np.linalg.norm(pieces[0].embedding) - 1) < 1e-2


async def test_csv_rows_and_keyword_search(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    csv = b"Part,Name\nNS-BAT-48V-100,Battery 4.8 kWh\nNS-WB-02,Wall bracket\n"
    await add_document(async_session, s3, org, csv, "text/csv")
    await worker.tick()
    hits = await search_pieces(async_session, org, "price of ns bat 48 v 100", None, 5)
    # Both rows are one piece, with the column names first.
    assert hits[0].piece.csv_row == 2
    assert hits[0].piece.text.startswith("Columns: Part | Name\nRow 2: NS-BAT-48V-100")


async def test_keyword_search_reads_the_file_name_once_per_document(
    async_session, worker, s3
) -> None:
    """Two warranties share their text; only their file names say the
    series. The file a question's series names ranks first, and the name's
    words stay out of the pieces' own words."""
    org = uuid.uuid4()
    body = b"# Terms\n\nThe warranty covers labour and parts for inverters.\n"
    for name in ("Warranty inverter QRV-J.md", "Warranty inverter QRV-X.md"):
        await add_document(async_session, s3, org, body, name=name)
    await worker.tick()
    hits = await search_pieces(
        async_session, org, "how long is the warranty of the QRV-X inverter", None, 5
    )
    assert hits[0].piece.document_name == "Warranty inverter QRV-X.md"
    docs = (
        await async_session.execute(
            select(KnowledgeDocument.name_terms).where(
                KnowledgeDocument.organization_id == org
            )
        )
    ).scalars()
    assert all(t and "'qrv'" in t for t in docs)
    for piece in await pieces_of(async_session, org):
        assert "qrv" not in piece.terms


async def test_a_new_worker_fills_name_words_an_old_one_left_out(
    async_session, session_factory, worker, s3, fake
) -> None:
    """A file the earlier version's worker made ready after the migration
    has no name words; the next worker start sets them."""
    org = uuid.uuid4()
    await add_document(
        async_session, s3, org, b"# Terms\n\nTwo years.\n", name="Warranty QRV-X.md"
    )
    await worker.tick()
    await async_session.execute(
        update(KnowledgeDocument)
        .where(KnowledgeDocument.organization_id == org)
        .values(name_terms=None)
    )
    await async_session.commit()

    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    restarted = KnowledgeIngestWorker(
        session_factory=scope, s3_factory=lambda: s3, embedder=lambda: fake
    )
    await restarted.tick()
    async_session.expire_all()
    stored = (
        await async_session.execute(
            select(KnowledgeDocument.name_terms).where(
                KnowledgeDocument.organization_id == org
            )
        )
    ).scalar_one()
    assert stored and "'qrv'" in stored


async def test_one_name_that_fails_never_stops_the_fill(
    async_session, worker, s3, monkeypatch
) -> None:
    org = uuid.uuid4()
    for name in ("Broken.md", "Warranty QRV-X.md"):
        await add_document(
            async_session, s3, org, b"# Terms\n\nTwo years.\n", name=name
        )
    await async_session.execute(
        update(KnowledgeDocument)
        .where(KnowledgeDocument.organization_id == org)
        .values(name_terms=None)
    )
    await async_session.commit()
    real = ingest_module.name_terms

    def name_terms(name: str) -> list[str]:
        if name == "Broken.md":
            return [""]
        return real(name)

    monkeypatch.setattr(ingest_module, "name_terms", name_terms)
    await worker._fill_name_terms()
    async_session.expire_all()
    stored = dict(
        (
            await async_session.execute(
                select(KnowledgeDocument.name, KnowledgeDocument.name_terms).where(
                    KnowledgeDocument.organization_id == org
                )
            )
        ).all()
    )
    assert stored["Broken.md"] is None
    assert "'qrv'" in stored["Warranty QRV-X.md"]


@pytest.mark.parametrize(
    "query", [search_module._KEYWORDS, search_module._HOLDING_KEYWORDS]
)
async def test_keyword_search_counts_each_word_once(async_session, query) -> None:
    # Each word's piece count runs once for the whole query, never once per
    # matched piece (that took seconds on a workspace of a few thousand).
    plan = await async_session.execute(
        text(f"EXPLAIN (FORMAT JSON) {query.text}"),
        {
            "org": uuid.uuid4(),
            "terms": ["battery", "warranty"],
            "term": "battery",
            "min_pieces": 20,
            "floor": 1.5,
            "limit": 20,
        },
    )
    shown = str(plan.scalar_one())
    assert "CTE df" in shown
    assert "name_df" not in query.text or "CTE name_df" in shown


async def test_search_never_crosses_workspaces(async_session, worker, s3) -> None:
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    await add_document(async_session, s3, mine, b"# Hours\n\nOpen nine to five.\n")
    await add_document(async_session, s3, theirs, NORTHGATE_MANUAL.encode())
    await worker.tick()
    vector = FakeEmbedder().one("error E-204 grid voltage")
    model = "fake-embedding"
    hits = await search_pieces(
        async_session, mine, "error E-204", vector, 5, model=model
    )
    assert all(h.piece.text.find("E-204") < 0 for h in hits)
    hits = await search_pieces(
        async_session, theirs, "error E-204", vector, 5, model=model
    )
    assert hits and "E-204" in hits[0].piece.text


async def test_vector_hits_need_the_floor(
    async_session, worker, s3, monkeypatch
) -> None:
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    vector = FakeEmbedder().one("warranty ten year purchase")
    model = "fake-embedding"
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    assert await search_pieces(async_session, org, "zzz", vector, 2, model=model)
    # Another model's vectors are never compared.
    assert not await search_pieces(async_session, org, "zzz", vector, 2, model="m2")
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", 1.01)
    assert not await search_pieces(async_session, org, "zzz", vector, 2, model=model)


async def test_excel_sheets_become_table_pieces_found_by_serial(
    async_session, worker, s3
) -> None:
    import io

    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Serials"
    sheet.append(["Serial", "Model"])
    for i in range(60):
        sheet.append([f"SNTEST{i:05d}", "NS-5000"])
    out = io.BytesIO()
    book.save(out)
    org = uuid.uuid4()
    doc_id = await add_document(
        async_session,
        s3,
        org,
        out.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert (doc.status, doc.piece_count) == ("ready", 3)
    hits = await search_pieces(async_session, org, "serial SNTEST00042", None, 3)
    assert hits[0].piece.text.startswith("Sheet: Serials\nColumns: Serial | Model")
    assert "SNTEST00042" in hits[0].piece.text


async def test_piece_limit_refuses_the_file(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    async_session.add(OrganizationKnowledge(organization_id=org, max_pieces=1))
    await async_session.commit()
    rows = "Part\n" + "\n".join(f"P-{i}" for i in range(60))
    doc_id = await add_document(async_session, s3, org, rows.encode(), "text/csv")
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "failed" and "more than 1 pieces" in doc.error
    count = await async_session.scalar(select(func.count()).select_from(KnowledgePiece))
    assert count == 0


async def test_wrong_type_is_refused(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"not a pdf", "application/pdf")
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "failed" and "damaged" in doc.error


async def test_bucket_error_waits_without_using_a_try(
    async_session, worker, s3
) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    s3.fail = True
    for _ in range(MAX_ATTEMPTS + 2):
        doc = await async_session.get(KnowledgeDocument, doc_id)
        doc.claimed_at = None
        await async_session.commit()
        await worker.tick()
        await async_session.refresh(doc)
        assert doc.status == "pending" and doc.attempts == 0
    s3.fail = False
    doc.claimed_at = None
    await async_session.commit()
    await worker.tick()
    await async_session.refresh(doc)
    assert doc.status == "ready"


async def test_other_errors_use_tries_then_fail(
    async_session, worker, s3, monkeypatch
) -> None:
    def broken(*_args):
        raise RuntimeError("the pieces cannot be read")

    monkeypatch.setattr(ingest_module, "_piece_rows", broken)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    for attempt in range(1, MAX_ATTEMPTS):
        await worker.tick()
        doc = await async_session.get(KnowledgeDocument, doc_id)
        await async_session.refresh(doc)
        assert doc.status == "pending" and doc.attempts == attempt
        doc.claimed_at = None
        await async_session.commit()
    # The last try fails the document at once.
    await worker.tick()
    await async_session.refresh(doc)
    assert doc.status == "failed" and doc.error == "the file could not be read"


async def test_many_spent_documents_fail_in_one_tick(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    ids = [await add_document(async_session, s3, org, b"Hi.") for _ in range(5)]
    for doc_id in ids:
        doc = await async_session.get(KnowledgeDocument, doc_id)
        doc.attempts = MAX_ATTEMPTS
    await async_session.commit()
    assert await worker.tick() == 0
    for doc_id in ids:
        doc = await async_session.get(KnowledgeDocument, doc_id)
        await async_session.refresh(doc)
        assert doc.status == "failed"


async def test_document_off_workspace_goes_back_to_held(
    async_session, worker, s3
) -> None:
    """Claimed while the knowledge base is off (a plan stopped before the
    read): held again, with no try used, never failed."""
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello.", enable=False)
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert (doc.status, doc.attempts, doc.error) == ("held", 0, None)
    assert await pieces_of(async_session, org) == []


async def held_document(
    session, s3, org: uuid.UUID, *, added_ago: timedelta = timedelta(0)
) -> uuid.UUID:
    """A document added while the workspace had no knowledge base."""
    doc_id = await add_document(
        session, s3, org, NORTHGATE_MANUAL.encode(), enable=False
    )
    doc = await session.get(KnowledgeDocument, doc_id)
    doc.status = "held"
    doc.created_at = doc.updated_at = datetime.now(timezone.utc) - added_ago
    await session.commit()
    return doc_id


async def status_of(session, doc_id: uuid.UUID) -> str | None:
    session.expire_all()
    doc = await session.get(KnowledgeDocument, doc_id)
    return doc.status if doc else None


async def test_held_document_is_read_once_the_knowledge_base_is_on(
    async_session, worker, s3
) -> None:
    """Held for days, then a plan: read through the normal queue, and the
    day limit counts from the release, so a wait for the bucket after it
    does not fail the file."""
    org = uuid.uuid4()
    doc_id = await held_document(async_session, s3, org, added_ago=timedelta(days=3))
    await worker.tick()
    assert await status_of(async_session, doc_id) == "held"
    async_session.add(OrganizationKnowledge(organization_id=org, source="plan"))
    await async_session.commit()
    s3.fail = True
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    assert doc.status == "pending" and doc.released_at is not None
    doc.claimed_at = None
    await async_session.commit()
    s3.fail = False
    await worker.tick()
    assert await status_of(async_session, doc_id) == "ready"
    assert await pieces_of(async_session, org)


async def test_a_file_with_a_mark_apart_from_its_letter_is_read(
    async_session, worker, s3
) -> None:
    """PDFs can write an accent as its own character. The piece is stored,
    also one that holds nothing but such marks."""
    org = uuid.uuid4()
    async_session.add(OrganizationKnowledge(organization_id=org))
    for body in ("Pump A \u0303 manual.".encode(), "\u00a8 \u02dc".encode()):
        doc_id = await add_document(async_session, s3, org, body, enable=False)
        for _ in range(3):
            await worker.tick()
        assert await status_of(async_session, doc_id) == "ready", body


async def test_released_files_keep_the_workspace_limits(
    async_session, worker, s3
) -> None:
    """Held under the smallest plan's limits, released into a workspace
    with smaller ones (a staff row): kept in the order added, as far as
    its limits go; the rest refused with the limit they pass."""
    org = uuid.uuid4()
    first = await held_document(async_session, s3, org, added_ago=timedelta(days=3))
    second = await held_document(async_session, s3, org, added_ago=timedelta(days=2))
    async_session.add(OrganizationKnowledge(organization_id=org, max_documents=1))
    await async_session.commit()
    for _ in range(3):
        await worker.tick()
    assert await status_of(async_session, first) == "ready"
    doc = await async_session.get(KnowledgeDocument, second)
    await async_session.refresh(doc)
    assert doc.status == "failed" and "limit of 1 documents" in doc.error

    big = uuid.uuid4()
    doc_id = await held_document(async_session, s3, big)
    async_session.add(OrganizationKnowledge(organization_id=big, max_file_bytes=10))
    await async_session.commit()
    for _ in range(3):
        await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "failed" and "larger than" in doc.error


async def test_released_file_read_once_is_not_checked_again(
    async_session, worker, s3
) -> None:
    """A released file read once and queued again (a re-read) keeps its
    place, as any re-read does, even under smaller limits since."""
    org = uuid.uuid4()
    doc_id = await held_document(async_session, s3, org)
    async_session.add(OrganizationKnowledge(organization_id=org))
    await async_session.commit()
    for _ in range(3):
        await worker.tick()
    assert await status_of(async_session, doc_id) == "ready"
    limits = await async_session.get(OrganizationKnowledge, org)
    limits.max_file_bytes = 10
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status, doc.claimed_at = "pending", None
    await async_session.commit()
    for _ in range(2):
        await worker.tick()
    assert await status_of(async_session, doc_id) == "ready"


async def test_expired_held_file_stays_whole_when_storage_fails(
    async_session, s3, monkeypatch
) -> None:
    """Storage fails on one file: that file keeps its row and object, the
    other goes; never a document without its file, never an object
    without its row."""
    real = access_module.delete_upload_objects
    org = uuid.uuid4()
    kept = await held_document(async_session, s3, org, added_ago=timedelta(days=41))
    await held_document(async_session, s3, org, added_ago=timedelta(days=40))
    doc = await async_session.get(KnowledgeDocument, kept)
    kept_key = (await async_session.get(FileUpload, doc.file_upload_id)).s3_key

    async def fails_once(client, key):
        if key == kept_key:
            raise RuntimeError("storage down")
        await real(client, key)

    monkeypatch.setattr(access_module, "delete_upload_objects", fails_once)
    assert await access_module.delete_expired_held(async_session, org, s3) == 1
    assert await documents_of(async_session, org) == 1
    assert await status_of(async_session, kept) == "held"
    assert [k for k in s3.objects if k.startswith(f"knowledge-documents/{org}/")] == [
        kept_key
    ]


async def test_released_file_still_fails_a_day_after_release(
    async_session, worker, s3
) -> None:
    org = uuid.uuid4()
    doc_id = await held_document(async_session, s3, org, added_ago=timedelta(days=5))
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status = "pending"
    doc.released_at = datetime.now(timezone.utc) - timedelta(days=2)
    async_session.add(OrganizationKnowledge(organization_id=org))
    await async_session.commit()
    await worker.tick()
    async_session.expire_all()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    assert doc.status == "failed" and doc.error == "the file could not be read"


@pytest.mark.parametrize(
    ("cloud", "added_ago", "turned_on", "kept"),
    [
        (True, timedelta(days=31), False, False),
        (True, timedelta(days=29), False, True),
        # A plan started: read, never deleted.
        (True, timedelta(days=31), True, True),
        # A self-hosted Hail keeps held files until its operator acts.
        (False, timedelta(days=31), False, True),
    ],
)
async def test_held_files_expire_on_the_cloud_after_30_days(
    async_session, worker, s3, monkeypatch, cloud, added_ago, turned_on, kept
) -> None:
    monkeypatch.setattr(ingest_module, "quotes_enabled", lambda: cloud)
    org = uuid.uuid4()
    doc_id = await held_document(async_session, s3, org, added_ago=added_ago)
    fresh = await held_document(async_session, s3, org)
    if turned_on:
        async_session.add(OrganizationKnowledge(organization_id=org))
        await async_session.commit()
    await worker.tick()
    assert (await status_of(async_session, doc_id) is not None) is kept
    assert await status_of(async_session, fresh) is not None
    stored = {k for k in s3.objects if k.startswith(f"knowledge-documents/{org}/")}
    assert len(stored) == (2 if kept else 1)


async def test_expired_held_rows_stay_deleted_when_the_sweep_fails(
    async_session, s3, monkeypatch
) -> None:
    """The objects are gone before the sweep: a failed sweep must not
    bring back rows whose files no longer exist."""
    org = uuid.uuid4()
    await held_document(async_session, s3, org, added_ago=timedelta(days=40))

    async def sweep_fails(*_args, **_kwargs):
        raise RuntimeError("list denied")

    monkeypatch.setattr(access_module, "_sweep_folder", sweep_fails)
    assert await access_module.delete_expired_held(async_session, org, s3) == 1
    assert await documents_of(async_session, org) == 0


@pytest.mark.parametrize("another_left", [False, True])
async def test_expired_held_delete_sweeps_objects_no_row_points_to(
    async_session, s3, another_left
) -> None:
    """Objects no row points to go with the expired files; a file still
    held keeps its objects."""
    org = uuid.uuid4()
    await held_document(async_session, s3, org, added_ago=timedelta(days=40))
    if another_left:
        await held_document(async_session, s3, org)
    kept = set(s3.objects)
    orphan = f"knowledge-documents/{org}/{uuid.uuid4()}.x"
    s3.objects[orphan] = b"left over"
    assert await access_module.delete_expired_held(async_session, org, s3) == 1
    assert orphan not in s3.objects
    assert len(kept & set(s3.objects)) == (1 if another_left else 0)


async def test_expired_held_delete_takes_a_batch_per_call(
    async_session, s3, monkeypatch
) -> None:
    """Storage calls run under the lock the plan sync waits on: one call
    deletes a small batch, oldest first, and the next takes the rest."""
    monkeypatch.setattr(access_module, "HELD_DELETE_BATCH", 1)
    org = uuid.uuid4()
    oldest = await held_document(async_session, s3, org, added_ago=timedelta(days=41))
    newer = await held_document(async_session, s3, org, added_ago=timedelta(days=40))
    assert await access_module.delete_expired_held(async_session, org, s3) == 1
    assert await status_of(async_session, oldest) is None
    assert await status_of(async_session, newer) == "held"
    assert await access_module.delete_expired_held(async_session, org, s3) == 1
    assert await documents_of(async_session, org) == 0


async def test_expired_held_delete_rechecks_under_the_lock(async_session, s3) -> None:
    """A plan written after the worker listed the workspace: nothing goes."""
    org = uuid.uuid4()
    doc_id = await held_document(async_session, s3, org, added_ago=timedelta(days=40))
    async_session.add(OrganizationKnowledge(organization_id=org))
    await async_session.commit()
    assert await access_module.delete_expired_held(async_session, org, s3) == 0
    assert await status_of(async_session, doc_id) == "held"
    assert s3.objects


async def test_plan_end_keeps_files_added_after_it(async_session, worker, s3) -> None:
    """The plan-end delete removes the plan's files and objects no row
    points to; files added since are held with their own clock and keep
    their objects."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    held = await held_document(async_session, s3, org)
    orphan = f"knowledge-documents/{org}/{uuid.uuid4()}.x"
    s3.objects[orphan] = b"left over"
    await worker.tick()
    await worker.tick()
    assert await documents_of(async_session, org) == 1
    assert await status_of(async_session, held) == "held"
    assert (
        len([k for k in s3.objects if k.startswith(f"knowledge-documents/{org}/")]) == 1
    )


async def test_plan_end_deletes_a_plan_file_held_again(
    async_session, worker, s3
) -> None:
    """Added during the plan, not read before it stopped: held again, then
    deleted with the plan's other files, as the cancel notice promises."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    doc = (
        await async_session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org)
        )
    ).scalar_one()
    doc.status = "held"
    doc.created_at = datetime.now(timezone.utc) - DUE - timedelta(minutes=5)
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 0
    assert not s3.objects


async def test_plan_end_deletes_a_file_read_after_a_late_end(
    async_session, worker, s3
) -> None:
    """Uploaded after the plan's end, but read because the end reached Hail
    late (the knowledge base was still on): the plan's file, deleted with
    the others."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    doc = (
        await async_session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org)
        )
    ).scalar_one()
    doc.status = "ready"
    upload = await async_session.get(FileUpload, doc.file_upload_id)
    upload.created_at = datetime.now(timezone.utc) - DUE + timedelta(seconds=30)
    doc.created_at = upload.created_at
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 0
    assert not s3.objects


async def test_plan_end_deletes_a_late_file_held_again_after_queueing(
    async_session, worker, s3
) -> None:
    """Added after the plan's end while its knowledge base was still on,
    then held again when the row went before the read (``released_at``
    set): the plan's file. Kept, it would stay for good, since the 30-day
    delete takes only files never queued."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    doc = (
        await async_session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org)
        )
    ).scalar_one()
    doc.status = "held"
    upload = await async_session.get(FileUpload, doc.file_upload_id)
    upload.created_at = datetime.now(timezone.utc) - DUE + timedelta(seconds=30)
    doc.created_at = upload.created_at
    doc.released_at = doc.created_at
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 0
    assert not s3.objects


async def test_plan_end_keeps_an_upload_started_after_it(
    async_session, worker, s3
) -> None:
    """A link or direct upload made after the plan ended, not added yet:
    the plan-end delete leaves it usable."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    upload_id = uuid.uuid4()
    upload = FileUpload(
        id=upload_id,
        organization_id=org,
        purpose="knowledge_document",
        filename="new.md",
        content_type="text/markdown",
        s3_key=object_key("knowledge_document", org, uuid.uuid4()) + ".a1",
        token_hash="hash",
        link_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    async_session.add(upload)
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 0
    async_session.expire_all()
    kept = await async_session.get(FileUpload, upload_id)
    assert kept.token_hash == "hash" and kept.first_used_at is None


async def test_plan_file_held_again_waits_for_the_payment_hold(
    async_session, worker, s3, monkeypatch
) -> None:
    """A plan's file held again, older than ``HELD_KEEP``, of a plan Stripe
    ended for failed payments: kept through the hold, never expired."""
    monkeypatch.setattr(ingest_module, "quotes_enabled", lambda: True)
    org = await ended_plan_workspace(
        async_session, s3, ended_ago=timedelta(days=5), end_reason="payment_failed"
    )
    doc = (
        await async_session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org)
        )
    ).scalar_one()
    doc_id = doc.id
    doc.status = "held"
    doc.created_at = doc.updated_at = datetime.now(timezone.utc) - timedelta(days=40)
    await async_session.commit()
    await worker.tick()
    assert await status_of(async_session, doc_id) == "held"


async def test_file_held_again_after_a_turn_off_is_kept(
    async_session, worker, s3, monkeypatch
) -> None:
    """Added while the knowledge base was on, put back to held because it
    was turned off before the read (a staff row removed): a turn-off keeps
    files, so the 30-day delete never takes it."""
    monkeypatch.setattr(ingest_module, "quotes_enabled", lambda: True)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello.", enable=False)
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "held" and doc.released_at is not None
    doc.created_at = doc.updated_at = datetime.now(timezone.utc) - timedelta(days=40)
    doc.released_at = doc.created_at
    await async_session.commit()
    await worker.tick()
    assert await status_of(async_session, doc_id) == "held"


async def test_held_files_stay_while_a_plan_is_open(
    async_session, worker, s3, monkeypatch
) -> None:
    """A plan still open with a failed payment: the plan sync removed the
    knowledge base row, but the files stay, as for the plan-end delete."""
    monkeypatch.setattr(ingest_module, "quotes_enabled", lambda: True)
    org = uuid.uuid4()
    await add_plan(async_session, org, ended_ago=None, status="past_due")
    await async_session.commit()
    doc_id = await held_document(async_session, s3, org, added_ago=timedelta(days=40))
    await worker.tick()
    assert await status_of(async_session, doc_id) == "held"


async def test_held_file_outlives_a_checkout_never_paid(
    async_session, worker, s3, monkeypatch
) -> None:
    """A file held on day 0, a checkout left unpaid and canceled by a new
    one on day 1: that end deletes nothing, and the file keeps its own
    30-day clock."""
    monkeypatch.setattr(ingest_module, "quotes_enabled", lambda: True)
    org = uuid.uuid4()
    doc_id = await held_document(async_session, s3, org, added_ago=timedelta(days=2))
    await add_plan(async_session, org, ended_ago=DUE, paid=False)
    await async_session.commit()
    await worker.tick()
    assert await status_of(async_session, doc_id) == "held"
    # Day 31: the 30-day delete is not held back by that end.
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.created_at = datetime.now(timezone.utc) - timedelta(days=31)
    await async_session.commit()
    await worker.tick()
    assert await status_of(async_session, doc_id) is None


async def test_plan_end_with_only_held_files_is_not_logged_overdue(
    async_session, worker, s3, caplog
) -> None:
    org = uuid.uuid4()
    await add_plan(async_session, org, ended_ago=PLAN_END_WINDOW + timedelta(hours=2))
    await async_session.commit()
    await held_document(async_session, s3, org)
    with caplog.at_level(logging.INFO, logger="hailhq.core.knowledge.ingest"):
        await worker.tick()
    assert not [r for r in caplog.records if str(org) in r.getMessage()]


async def test_held_file_from_an_upload_begun_in_the_plan_is_not_logged_overdue(
    async_session, worker, s3, caplog
) -> None:
    """Upload begun during the plan, finished after its end: a held file
    with its own clock. Another workspace's later plan end must not count."""
    org = uuid.uuid4()
    ended_ago = PLAN_END_WINDOW + timedelta(hours=2)
    await add_plan(async_session, org, ended_ago=ended_ago)
    other = uuid.uuid4()
    await add_plan(async_session, other, ended_ago=timedelta(minutes=1))
    await async_session.commit()
    await held_document(async_session, s3, other)
    doc_id = await held_document(async_session, s3, org, added_ago=timedelta(hours=1))
    doc = await async_session.get(KnowledgeDocument, doc_id)
    upload = await async_session.get(FileUpload, doc.file_upload_id)
    upload.created_at = datetime.now(timezone.utc) - ended_ago - timedelta(hours=1)
    await async_session.commit()
    with caplog.at_level(logging.INFO, logger="hailhq.core.knowledge.ingest"):
        await worker.tick()
    assert not [r for r in caplog.records if str(org) in r.getMessage()]
    assert await status_of(async_session, doc_id) == "held"


async def test_closed_workspace_held_files_are_deleted(
    async_session, worker, s3
) -> None:
    org = uuid.uuid4()
    await held_document(async_session, s3, org)
    async_session.add(
        OrgClosure(
            organization_id=org, closed_at=datetime.now(timezone.utc), source="test"
        )
    )
    await async_session.commit()
    await worker.tick()
    assert not s3.objects
    assert await documents_of(async_session, org) == 0


async def test_closed_workspace_knowledge_is_deleted(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    async_session.add(
        OrgClosure(
            organization_id=org, closed_at=datetime.now(timezone.utc), source="test"
        )
    )
    await async_session.commit()
    await worker.tick()
    assert not s3.objects
    for model in (KnowledgeDocument, KnowledgePiece, OrganizationKnowledge):
        assert not await async_session.scalar(select(func.count()).select_from(model))


def plan_row(
    org: uuid.UUID,
    *,
    ended_ago: timedelta | None,
    written_ago: timedelta | None = None,
    status: str | None = None,
    end_reason: str | None = "cancellation_requested",
) -> OrganizationPlan:
    """A Pro plan: ended ``ended_ago`` before now (the end written
    ``written_ago`` ago, the same by default), or open (None)."""
    now = datetime.now(timezone.utc)
    ended = ended_ago is not None
    return OrganizationPlan(
        organization_id=org,
        tier="pro",
        step_hours=10,
        billing_interval="month",
        status=status or ("canceled" if ended else "active"),
        stripe_customer_id="cus_test",
        stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
        started_at=now - timedelta(days=40),
        current_period_end=now - ended_ago if ended else now + timedelta(days=20),
        ended_at=now - ended_ago if ended else None,
        end_reason=end_reason if ended else None,
        updated_at=(
            now - (written_ago if written_ago is not None else ended_ago)
            if ended
            else now
        ),
    )


async def add_plan(session, org: uuid.UUID, *, paid: bool = True, **plan) -> None:
    """Add ``plan_row``; a paid one gets the allowance row the billing site
    writes while a Pro or Business plan is active. ``paid=False``: a
    checkout never paid."""
    row = plan_row(org, **plan)
    session.add(row)
    await session.flush()
    if paid:
        now = datetime.now(timezone.utc)
        session.add(
            PlanAllowance(
                organization_id=org,
                plan_id=row.id,
                period_start=now - timedelta(days=40),
                period_end=now - timedelta(days=10),
                included_minutes=Decimal(600),
                included_texts=0,
                included_emails=0,
                included_numbers=1,
            )
        )
        await session.flush()


async def ended_plan_workspace(session, s3, **plan) -> uuid.UUID:
    """A workspace with a document whose plan ended: the billing site
    deleted its plan knowledge base row."""
    org = uuid.uuid4()
    doc_id = await add_document(session, s3, org, NORTHGATE_MANUAL.encode())
    # Uploaded during the plan: before its end.
    doc = await session.get(KnowledgeDocument, doc_id)
    upload = await session.get(FileUpload, doc.file_upload_id)
    upload.created_at = datetime.now(timezone.utc) - timedelta(days=45)
    await add_plan(session, org, **plan)
    await session.commit()
    await session.delete(await session.get(OrganizationKnowledge, org))
    await session.commit()
    return org


async def documents_of(session, org: uuid.UUID) -> int:
    session.expire_all()
    return await session.scalar(
        select(func.count())
        .select_from(KnowledgeDocument)
        .where(KnowledgeDocument.organization_id == org)
    )


DUE = PLAN_END_GRACE + timedelta(minutes=1)


async def test_ended_plan_knowledge_is_deleted_after_the_grace(
    async_session, worker, s3
) -> None:
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    await worker.tick()
    assert not s3.objects
    assert await documents_of(async_session, org) == 0
    assert not await async_session.scalar(
        select(func.count())
        .select_from(FileUpload)
        .where(FileUpload.organization_id == org)
    )


@pytest.mark.parametrize(
    "plan",
    [
        # Inside the grace.
        {"ended_ago": PLAN_END_GRACE - timedelta(minutes=5)},
        # A late end webhook: ended long ago, written just now.
        {"ended_ago": timedelta(hours=5), "written_ago": timedelta(minutes=5)},
        # Ended before the window: staff turned it off later, files kept.
        {"ended_ago": PLAN_END_WINDOW + timedelta(days=1)},
        # A checkout never paid is not a paid plan: expired, or canceled
        # by a new checkout.
        {"ended_ago": DUE, "status": "incomplete_expired"},
        {"ended_ago": DUE, "paid": False},
        # Stripe ended it after every card retry failed: kept for the hold.
        {"ended_ago": timedelta(days=2), "end_reason": "payment_failed"},
        {
            "ended_ago": PLAN_END_PAYMENT_HOLD - timedelta(hours=1),
            "end_reason": "payment_failed",
        },
    ],
)
async def test_ended_plan_knowledge_is_not_due(async_session, worker, s3, plan) -> None:
    org = await ended_plan_workspace(async_session, s3, **plan)
    await worker.tick()
    assert s3.objects
    assert await documents_of(async_session, org) == 1


@pytest.mark.parametrize("keeps", ["open_plan", "staff_row", "plan_row"])
async def test_ended_plan_knowledge_is_kept(async_session, worker, s3, keeps) -> None:
    """A new plan (any status, a failed payment too), a staff row or a new
    plan's knowledge base row keeps the files."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=timedelta(days=2))
    if keeps == "open_plan":
        await add_plan(async_session, org, ended_ago=None, status="past_due")
    else:
        async_session.add(
            OrganizationKnowledge(
                organization_id=org, source="staff" if keeps == "staff_row" else "plan"
            )
        )
    await async_session.commit()
    await worker.tick()
    assert s3.objects
    assert await documents_of(async_session, org) == 1


async def test_failed_payment_keeps_the_files(async_session, worker, s3) -> None:
    """An open plan with a failed payment (no ended plan) is never swept,
    even with its knowledge base row deleted."""
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await add_plan(async_session, org, ended_ago=None, status="past_due")
    await async_session.commit()
    await async_session.delete(await async_session.get(OrganizationKnowledge, org))
    await async_session.commit()
    await worker.tick()
    assert s3.objects
    assert await documents_of(async_session, org) == 1


async def test_plan_bought_after_the_list_keeps_the_files(
    async_session, session_factory, worker, s3, monkeypatch
) -> None:
    """A new plan written after the sweep listed the workspace and before
    the delete: the delete checks again under the lock and deletes
    nothing."""
    org = await ended_plan_workspace(async_session, s3, ended_ago=timedelta(days=2))
    real = ingest_module.delete_ended_plan_knowledge
    calls = []

    async def new_plan_first(db, organization_id, store):
        async with session_factory() as other:
            await add_plan(other, organization_id, ended_ago=None)
            await other.commit()
        result = await real(db, organization_id, store)
        calls.append(result)
        return result

    monkeypatch.setattr(ingest_module, "delete_ended_plan_knowledge", new_plan_first)
    await worker.tick()
    assert calls == [None]
    assert s3.objects
    assert await documents_of(async_session, org) == 1


@pytest.mark.parametrize(
    ("end_reason", "ended_ago"),
    [
        ("cancellation_requested", DUE),
        ("payment_disputed", DUE),
        # No reason recorded (the site not writing it yet): held like a
        # failed payment, the safe side.
        (None, PLAN_END_PAYMENT_HOLD + DUE),
        ("payment_failed", PLAN_END_PAYMENT_HOLD + DUE),
    ],
)
async def test_files_are_deleted_when_due_for_each_end_reason(
    async_session, worker, s3, end_reason, ended_ago
) -> None:
    """A customer's own cancel: at the end. Failed payments: after the hold."""
    org = await ended_plan_workspace(
        async_session, s3, ended_ago=ended_ago, end_reason=end_reason
    )
    await worker.tick()
    assert await documents_of(async_session, org) == 0


async def test_tagged_documents_are_deleted_with_their_tags(
    async_session, worker, s3
) -> None:
    org = await ended_plan_workspace(async_session, s3, ended_ago=DUE)
    doc = (
        await async_session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org)
        )
    ).scalar_one()
    async_session.add(
        KnowledgeTagValue(
            organization_id=org, type="brand", value_key="northgate", value="Northgate"
        )
    )
    await async_session.flush()
    async_session.add(
        KnowledgeDocumentTag(
            organization_id=org,
            document_id=doc.id,
            type="brand",
            value_key="northgate",
            is_manual=True,
        )
    )
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 0
    for model in (KnowledgeDocumentTag, KnowledgeTagValue):
        assert not await async_session.scalar(
            select(func.count()).select_from(model).where(model.organization_id == org)
        )


async def test_the_latest_end_sets_the_date(async_session, worker, s3) -> None:
    """An older failed-payment end never holds back a later cancel."""
    org = await ended_plan_workspace(
        async_session, s3, ended_ago=timedelta(days=5), end_reason="payment_failed"
    )
    await add_plan(
        async_session,
        org,
        ended_ago=timedelta(days=2),
        end_reason="cancellation_requested",
    )
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 0


async def test_paying_during_the_hold_keeps_the_files(
    async_session, worker, s3
) -> None:
    """A failed-payment end, then a new paid plan inside the hold: the
    files stay for the new plan."""
    org = await ended_plan_workspace(
        async_session, s3, ended_ago=timedelta(days=10), end_reason="payment_failed"
    )
    await add_plan(async_session, org, ended_ago=None)
    async_session.add(OrganizationKnowledge(organization_id=org, source="plan"))
    await async_session.commit()
    await worker.tick()
    assert await documents_of(async_session, org) == 1


async def test_each_workspace_is_due_on_its_own_end(async_session, worker, s3) -> None:
    """A fresh end in one workspace never holds back another's delete."""
    due = await ended_plan_workspace(async_session, s3, ended_ago=timedelta(days=2))
    fresh = await ended_plan_workspace(
        async_session, s3, ended_ago=timedelta(minutes=5)
    )
    await worker.tick()
    assert await documents_of(async_session, due) == 0
    assert await documents_of(async_session, fresh) == 1


async def test_overdue_files_are_logged_once(async_session, worker, s3, caplog) -> None:
    org = await ended_plan_workspace(
        async_session, s3, ended_ago=PLAN_END_WINDOW + timedelta(hours=2)
    )
    with caplog.at_level(logging.ERROR, logger="hailhq.core.knowledge.ingest"):
        await worker.tick()
        await worker.tick()
    lines = [r for r in caplog.records if "past its delete window" in r.getMessage()]
    assert len(lines) == 1 and str(org) in lines[0].getMessage()
    assert await documents_of(async_session, org) == 1


async def test_failed_storage_delete_rolls_back_the_rows(async_session, s3) -> None:
    org = await ended_plan_workspace(async_session, s3, ended_ago=timedelta(days=2))
    s3.delete_fails = True
    with pytest.raises(PlanEndDeleteFailed):
        await delete_ended_plan_knowledge(async_session, org, s3)
    assert await documents_of(async_session, org) == 1
    s3.delete_fails = False
    assert await delete_ended_plan_knowledge(async_session, org, s3) == 1
    assert not s3.objects


async def test_delete_org_knowledge_keeps_other_workspaces(
    async_session, worker, s3
) -> None:
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    await add_document(async_session, s3, mine, b"Mine.")
    await add_document(async_session, s3, theirs, b"Theirs.")
    await worker.tick()
    assert await delete_org_knowledge(async_session, mine, s3) == 1
    left = (await async_session.execute(select(KnowledgeDocument))).scalars().all()
    assert [d.organization_id for d in left] == [theirs]


async def test_agent_uses_knowledge_needs_both_switches(async_session) -> None:
    """The agent's switch, the workspace's knowledge base, and a
    document."""
    org = uuid.uuid4()
    agent = Agent(organization_id=org, name="a", system_prompt="p", knowledge=True)
    async_session.add(agent)
    await async_session.commit()
    assert not await agent_uses_knowledge(async_session, org, agent.id)
    async_session.add(OrganizationKnowledge(organization_id=org))
    await async_session.commit()
    assert not await agent_uses_knowledge(async_session, org, agent.id)
    await add_document_row(async_session, org, "failed")
    await async_session.commit()
    assert not await agent_uses_knowledge(async_session, org, agent.id)
    await add_document_row(async_session, org, "pending")
    await async_session.commit()
    assert await agent_uses_knowledge(async_session, org, agent.id)
    assert not await agent_uses_knowledge(async_session, uuid.uuid4(), agent.id)


def test_memory_index_hybrid(monkeypatch) -> None:
    fake = FakeEmbedder()
    texts = [
        "Error E-204 means the grid voltage is out of range.",
        "The inverter has a ten year warranty.",
        "Mount it on a vertical wall.",
    ]
    pieces = [Piece(uuid.uuid4(), uuid.uuid4(), "m.md", t) for t in texts]
    index = MemoryIndex(pieces, np.stack([fake.one(t) for t in texts]))
    hits = index.search("what does e 204 mean", fake.one("e 204"), 3)
    assert hits[0].piece.text.startswith("Error E-204")
    assert index.search("yes thanks", fake.one("yes thanks"), 3) == []
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    hits = index.search("zzz", fake.one("warranty"), 1)
    assert hits[0].piece.text.startswith("The inverter")


def test_memory_index_piece_without_vector_is_found_by_words(monkeypatch) -> None:
    """A zero row (no vector of the current model) never matches by meaning,
    even with no floor, but its words still find it."""
    fake = FakeEmbedder()
    texts = ["The inverter has a ten year warranty.", "Mount it on a wall."]
    pieces = [Piece(uuid.uuid4(), uuid.uuid4(), "m.md", t) for t in texts]
    vectors = np.stack([np.zeros(1536, np.float32), fake.one(texts[1])])
    index = MemoryIndex(pieces, vectors)
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    hits = index.search("zzz", fake.one("warranty"), 2)
    assert [h.piece.text for h in hits] == [texts[1]]
    hits = index.search("ten year warranty", None, 2)
    assert hits[0].piece.text == texts[0]


async def test_closed_workspace_with_only_uploads_is_cleaned(
    async_session, worker, s3
) -> None:
    """A closed workspace that uploaded files but made no document (and its
    limits row) is found and cleaned too."""
    org = uuid.uuid4()
    async_session.add(OrganizationKnowledge(organization_id=org))
    upload_id = uuid.uuid4()
    key = object_key("knowledge_document", org, upload_id) + ".a"
    s3.objects[key] = b"x"
    async_session.add(
        FileUpload(
            id=upload_id,
            organization_id=org,
            purpose="knowledge_document",
            filename="f.md",
            content_type="text/markdown",
            s3_key=key,
            size_bytes=1,
            uploaded_at=datetime.now(timezone.utc),
        )
    )
    async_session.add(
        OrgClosure(
            organization_id=org, closed_at=datetime.now(timezone.utc), source="test"
        )
    )
    await async_session.commit()
    await worker.tick()
    assert not s3.objects
    assert await async_session.get(FileUpload, upload_id) is None
    assert await async_session.get(OrganizationKnowledge, org) is None


async def test_access_denied_uses_tries_then_fails(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    s3.error_code = "AccessDenied"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        await worker.tick()
        doc = await async_session.get(KnowledgeDocument, doc_id)
        await async_session.refresh(doc)
        assert doc.attempts == attempt
        doc.claimed_at = None
        await async_session.commit()
    assert doc.status == "failed"


async def test_missing_object_fails_at_once(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    s3.error_code = "NoSuchKey"
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "failed" and doc.error == "the file is no longer stored"


@pytest.mark.parametrize("stored", [b"Hello", b"Hello there!!"])
async def test_stored_size_must_match(async_session, worker, s3, stored) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    key = next(iter(s3.objects))
    s3.objects[key] = stored
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "failed" and doc.error == "the file could not be read"


async def test_stale_pending_document_fails(async_session, worker, s3) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    await async_session.commit()
    await worker.tick()
    await async_session.refresh(doc)
    assert doc.status == "failed" and doc.error == "the file could not be read"


async def test_stale_counts_from_the_upload_even_after_waits(
    async_session, worker, s3
) -> None:
    # A document that only waited (no try used, recent updated_at) still
    # fails a day after it was added.
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    doc.updated_at = datetime.now(timezone.utc)
    doc.attempts = 0
    await async_session.commit()
    await worker.tick()
    await async_session.refresh(doc)
    assert doc.status == "failed" and doc.error == "the file could not be read"


async def test_a_file_put_back_to_be_read_again_is_read_not_failed(
    async_session, worker, s3
) -> None:
    """The re-read runbook puts an old ready file back in the queue: the day
    wait counts only for a file never read, so it is read again."""
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready" and doc.piece_count > 0
    doc.created_at = datetime.now(timezone.utc) - timedelta(days=30)
    doc.status, doc.claimed_at, doc.attempts = "pending", None, 0
    await async_session.commit()
    await worker.tick()
    await async_session.refresh(doc)
    assert doc.status == "ready" and doc.error is None


@pytest.mark.parametrize("kind", ["text/csv", "text/markdown"])
async def test_one_file_may_give_all_the_pieces_a_workspace_holds(
    async_session, worker, s3, kind
) -> None:
    """A long file has no limit of its own: many more pieces than an insert
    or an embedding pass takes, in the file's order."""
    org = uuid.uuid4()
    data = (
        "Part\n" + "\n".join(f"P-{i}" for i in range(110_000))
        if kind == "text/csv"
        else "\n\n".join(f"# Part {i}\n\n" + "Words here. " * 90 for i in range(4_200))
    )
    doc_id = await add_document(async_session, s3, org, data.encode(), kind)
    row = await async_session.get(OrganizationKnowledge, org)
    row.max_pieces = 100_000
    await async_session.commit()
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready", doc.error
    assert doc.piece_count > 4_000
    pieces = (
        await async_session.execute(
            select(KnowledgePiece.ordinal, KnowledgePiece.text)
            .where(KnowledgePiece.document_id == doc_id)
            .order_by(KnowledgePiece.ordinal)
        )
    ).all()
    assert [p.ordinal for p in pieces] == list(range(doc.piece_count))
    last = "P-109999" if kind == "text/csv" else "Part 4199"
    assert last in pieces[-1].text


async def test_writing_the_pieces_holds_no_lock_others_wait_on(
    async_session, session_factory, worker, s3, monkeypatch
) -> None:
    """A long file takes long to write: uploads and the plan sync go on."""
    org = uuid.uuid4()
    real = ingest_module._piece_rows
    free: list[bool] = []

    async def lock_is_free() -> bool:
        async with session_factory() as db:
            await db.execute(text("SET LOCAL lock_timeout = '200ms'"))
            try:
                await access_module.knowledge_lock(db, org)
                await access_module.key_lock(db, "knowledge:global-cap")
            except OperationalError:
                return False
            return True

    def rows(path, ids):
        free.append(
            asyncio.run_coroutine_threadsafe(lock_is_free(), loop).result(timeout=10)
        )
        yield from real(path, ids)

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(ingest_module, "_piece_rows", rows)
    await add_document(async_session, s3, org, b"Hello there.")
    await worker.tick()
    assert free == [True]
    assert len(await pieces_of(async_session, org)) == 1


async def test_writing_the_pieces_leaves_the_large_file_slot_free(
    async_session, worker, s3, monkeypatch
) -> None:
    """A whole-file tag search of another large file does not wait for it."""
    monkeypatch.setattr("hailhq.core.isolated_process.LARGE_FILE_BYTES", 1)
    real = worker._store
    free: list[bool] = []

    async def store(*args):
        try:
            async with ingest_module.large_file_slot(2, 0.2):
                free.append(True)
        except TimeoutError:
            free.append(False)
        return await real(*args)

    monkeypatch.setattr(ingest_module, "LARGE_FILE_BYTES", 1)
    monkeypatch.setattr(worker, "_store", store)
    org = uuid.uuid4()
    await add_document(async_session, s3, org, b"Hello there.")
    await worker.tick()
    assert free == [True]
    assert len(await pieces_of(async_session, org)) == 1


async def test_a_stop_while_the_pieces_are_read_stays_a_stop(
    async_session, worker, s3, monkeypatch
) -> None:
    reading, go_on = threading.Event(), threading.Event()

    def slow(*_args):
        reading.set()
        go_on.wait(10)
        yield []

    monkeypatch.setattr(ingest_module, "_piece_rows", slow)
    doc_id = await add_document(async_session, s3, uuid.uuid4(), b"Hello there.")
    tick = asyncio.create_task(worker.tick())
    try:
        assert await asyncio.to_thread(reading.wait, 20)
        tick.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tick
    finally:
        go_on.set()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.stored_bytes == 0


async def test_a_stop_after_the_pieces_are_written_keeps_their_room(
    async_session, worker, s3, monkeypatch
) -> None:
    write = worker._write_pieces

    async def written_then_stopped(*args):
        await write(*args)
        raise asyncio.CancelledError

    monkeypatch.setattr(worker, "_write_pieces", written_then_stopped)
    doc_id = await add_document(async_session, s3, uuid.uuid4(), b"Hello there.")
    with pytest.raises(asyncio.CancelledError):
        await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready" and doc.stored_bytes > 0


async def test_a_failed_write_gives_its_room_back(
    async_session, worker, s3, monkeypatch
) -> None:
    def broken(*_args):
        raise RuntimeError("the pieces cannot be read")

    monkeypatch.setattr(ingest_module, "_piece_rows", broken)
    doc_id = await add_document(async_session, s3, uuid.uuid4(), b"Hello there.")
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert (doc.status, doc.stored_bytes) == ("pending", 0)


async def test_a_crashed_write_gives_its_room_back_when_the_file_is_refused(
    async_session, worker, s3
) -> None:
    """A worker killed while it wrote the pieces leaves its room taken: the
    next claim gives it back, also when that try refuses the file."""
    doc_id = await add_document(async_session, s3, uuid.uuid4(), b"   ")
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status, doc.attempts, doc.stored_bytes = "processing", 1, 5_000_000
    doc.claimed_at = datetime.now(timezone.utc) - ingest_module.LEASE * 2
    await async_session.commit()
    await worker.tick()
    await async_session.refresh(doc)
    assert (doc.status, doc.stored_bytes) == ("failed", 0)


async def test_a_disk_filled_by_the_read_makes_the_file_wait(
    async_session, worker, s3, monkeypatch
) -> None:
    async def full(*_args, **_kwargs) -> bytes:
        return json.dumps({"disk": errno.ENOSPC}).encode()

    monkeypatch.setattr(ingest_module, "run_isolated", full)
    doc_id = await add_document(async_session, s3, uuid.uuid4(), b"Hello there.")
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "pending" and doc.attempts == 0


def test_folders_of_killed_reads_are_deleted(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ingest_module, "gettempdir", lambda: str(tmp_path))
    old, new, other = (
        tmp_path / name for name in ("hail-knowledge-a", "hail-knowledge-b", "else")
    )
    for folder in (old, new, other):
        folder.mkdir()
        (folder / "file").write_bytes(b"x")
    past = time.time() - ingest_module.LEASE.total_seconds() - 60
    for path in (old / "file", old, other / "file", other, new):
        os.utime(path, (past, past))  # new/file: a download still writes to it
    ingest_module.sweep_folders()
    assert not old.exists() and new.exists() and other.exists()


async def test_a_file_waits_for_disk_space_and_uses_no_try(
    async_session, worker, s3, monkeypatch
) -> None:
    full = SimpleNamespace(free=0, total=1)
    monkeypatch.setattr(ingest_module.shutil, "disk_usage", lambda _: full)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    s3.fetch_file = AsyncMock()
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "pending" and doc.attempts == 0
    s3.fetch_file.assert_not_called()


def test_no_reason_gives_the_customer_work() -> None:
    """A file that cannot be used says what is true of it. Hail retries and
    makes room; it never tells a person to edit, split or send a file again."""
    for module in (ingest_module, decode_module, cut_module, access_module):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if "\n" in node.value:
                    continue  # docstrings and SQL
                assert not re.search(
                    r"split it|smaller files|(upload|add) it again|delete (it|a|one)\b",
                    node.value,
                ), node.value


async def test_failed_bucket_delete_turns_off_and_keeps_rows(async_session, s3) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    link = FileUpload(
        organization_id=org,
        purpose="knowledge_document",
        filename="next.md",
        content_type="text/markdown",
        s3_key=f"knowledge-documents/{org}/link",
        token_hash="pending-link",
    )
    async_session.add(link)
    await async_session.commit()
    link_id = link.id

    async def broken(prefix, **_kwargs):
        raise ConnectionError("bucket down")

    s3.delete_prefix = broken
    with pytest.raises(ConnectionError):
        await delete_org_knowledge(async_session, org, s3)
    async_session.expire_all()
    # Off at once, and the unused link no longer works.
    assert await async_session.get(OrganizationKnowledge, org) is None
    assert (await async_session.get(FileUpload, link_id)).token_hash is None
    # The rows stay for the retry.
    assert await async_session.get(KnowledgeDocument, doc_id) is not None


async def test_full_delete_empties_the_folder(async_session, s3) -> None:
    org = uuid.uuid4()
    await add_document(async_session, s3, org, b"Old file.")
    # An object whose row is already gone (a cut-off PUT).
    orphan = f"knowledge-documents/{org}/{uuid.uuid4()}.x"
    s3.objects[orphan] = b"left over"
    other = uuid.uuid4()
    await add_document(async_session, s3, other, b"Another workspace.")
    assert await delete_org_knowledge(async_session, org, s3) == 1
    assert not any(k.startswith(f"knowledge-documents/{org}/") for k in s3.objects)
    assert any(k.startswith(f"knowledge-documents/{other}/") for k in s3.objects)


async def test_upload_added_after_turning_on_again_is_kept(async_session, s3) -> None:
    """Turned on again during a delete, a workspace keeps what it adds: the
    folder sweep runs only while it is still off."""
    org = uuid.uuid4()
    old_doc = await add_document(async_session, s3, org, b"Old file.")
    old_keys = set(s3.objects)
    orphan = f"knowledge-documents/{org}/{uuid.uuid4()}.x"
    s3.objects[orphan] = b"left over"
    plain_delete = s3.delete_prefix
    new_id = uuid.uuid4()
    new_key = object_key("knowledge_document", org, new_id) + ".b"

    async def delete_and_turn_on(prefix, **kwargs):
        result = await plain_delete(prefix, **kwargs)
        if new_key not in s3.objects:
            async_session.add(OrganizationKnowledge(organization_id=org))
            s3.objects[new_key] = b"New file."
            async_session.add(
                FileUpload(
                    id=new_id,
                    organization_id=org,
                    purpose="knowledge_document",
                    filename="new.md",
                    content_type="text/markdown",
                    s3_key=new_key,
                    size_bytes=9,
                    uploaded_at=datetime.now(timezone.utc),
                )
            )
            await async_session.commit()
        return result

    s3.delete_prefix = delete_and_turn_on
    assert await delete_org_knowledge(async_session, org, s3) == 1
    async_session.expire_all()
    assert await async_session.get(KnowledgeDocument, old_doc) is None
    assert not old_keys & set(s3.objects)
    assert await async_session.get(FileUpload, new_id) is not None
    assert new_key in s3.objects
    # Not swept while on: the orphan waits for the next delete.
    assert orphan in s3.objects


async def test_failed_folder_sweep_raises_after_rows_and_reruns(
    async_session, s3
) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, b"Hello there.")
    orphan = f"knowledge-documents/{org}/{uuid.uuid4()}.x"
    s3.objects[orphan] = b"left over"
    plain_delete = s3.delete_prefix

    async def folder_fails(prefix, **kwargs):
        if prefix == f"knowledge-documents/{org}/":
            raise ConnectionError("bucket down")
        return await plain_delete(prefix, **kwargs)

    s3.delete_prefix = folder_fails
    with pytest.raises(FolderSweepFailed) as failed:
        await delete_org_knowledge(async_session, org, s3)
    assert failed.value.documents == 1
    async_session.expire_all()
    assert await async_session.get(KnowledgeDocument, doc_id) is None
    assert orphan in s3.objects
    # Run again: the sweep finishes.
    s3.delete_prefix = plain_delete
    assert await delete_org_knowledge(async_session, org, s3) == 0
    assert orphan not in s3.objects


async def test_listed_upload_cannot_become_a_document_mid_delete(
    async_session, s3
) -> None:
    org = uuid.uuid4()
    async_session.add(OrganizationKnowledge(organization_id=org))
    upload = FileUpload(
        organization_id=org,
        purpose="knowledge_document",
        filename="f.md",
        content_type="text/markdown",
        s3_key=f"knowledge-documents/{org}/u",
        size_bytes=1,
        uploaded_at=datetime.now(timezone.utc),
    )
    async_session.add(upload)
    await async_session.commit()
    first = []
    plain_delete = s3.delete_prefix

    async def check(prefix, **kwargs):
        if not first:
            row = await async_session.get(FileUpload, upload.id)
            await async_session.refresh(row)
            first.append(row.first_used_at is not None)
        return await plain_delete(prefix, **kwargs)

    s3.delete_prefix = check
    await delete_org_knowledge(async_session, org, s3)
    # Marked used before the first storage call.
    assert first == [True]


def test_sweep_failure_message_is_short() -> None:
    long = FolderSweepFailed(2, RuntimeError("AccessDenied\n" + "x" * 500))
    assert "(RuntimeError: AccessDenied)" in str(long)
    one_line = FolderSweepFailed(1, RuntimeError("y" * 500))
    assert str(one_line).count("y") == 200
    empty = FolderSweepFailed(1, TimeoutError())
    assert "(TimeoutError)" in str(empty)


def test_database_errors_never_show_their_text() -> None:
    db_error = OperationalError("DELETE FROM x WHERE id = :id", {"id": "v"}, None)
    assert "DELETE" not in short_cause(db_error) and "v" not in short_cause(db_error)
    assert involves_database(StatementError("bad", "SELECT 1", {}, None))
    try:
        try:
            raise db_error
        except OperationalError:
            raise RuntimeError("later") from None
    except RuntimeError as wrapped:
        # ``from None`` hides the cause but the context still holds it.
        assert involves_database(wrapped)
    assert not involves_database(RuntimeError("plain"))
    group = getattr(builtins, "ExceptionGroup")  # noqa: B009 (3.11+ name)
    assert involves_database(group("tasks", [db_error]))


def test_log_failure_shows_shape_never_messages(caplog) -> None:
    log = logging.getLogger("test.knowledge")
    try:
        try:
            raise ValueError("text from the customer's file")
        except ValueError as err:
            raise OSError("connection refused") from err
    except OSError as exc:
        with caplog.at_level(logging.ERROR, logger="test.knowledge"):
            log_failure(log, "step failed", exc)
    text = caplog.text
    assert "OSError" in text and "ValueError" in text
    assert "customer" not in text and "refused" not in text


def test_log_failure_shows_group_members_and_their_causes(caplog) -> None:
    log = logging.getLogger("test.knowledge")
    try:
        raise KeyError("secret key")
    except KeyError as err:
        member = RuntimeError("wrapped")
        member.__cause__ = err
    group = getattr(builtins, "ExceptionGroup")("tasks", [member])  # noqa: B009
    with caplog.at_level(logging.ERROR, logger="test.knowledge"):
        log_failure(log, "step failed", group)
    assert "[RuntimeError" in caplog.text and "KeyError" in caplog.text
    assert "secret" not in caplog.text


async def test_embedding_api_failure_keeps_keywords_then_retries(
    async_session, worker, s3, fake
) -> None:
    """An embedding API error never fails the document: its pieces are
    ready and found by words, and a later pass (after the backoff) embeds
    them."""
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    fake.fail = True
    assert await worker.tick() == 1
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready"
    pieces = await pieces_of(async_session, org)
    assert pieces and all(p.embedding is None for p in pieces)
    assert all(p.embedding_model is None for p in pieces)
    hits = await search_pieces(async_session, org, "error E-204", None, 3)
    assert hits and "E-204" in hits[0].piece.text
    # Waiting: the next tick sends nothing.
    fake.fail = False
    calls = fake.calls
    await worker.tick()
    assert fake.calls == calls
    worker._embed_after = 0.0
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert all(p.embedding_model == "fake-embedding" for p in pieces)


async def test_model_change_reembeds_every_piece(
    async_session, worker, s3, fake, monkeypatch
) -> None:
    """After the configured model changes, search compares only vectors of
    the new model, and the embedding pass replaces the old ones."""
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    vector = fake.one("warranty")
    assert await search_pieces(
        async_session, org, "zzz", vector, 3, model="fake-embedding"
    )
    fake.model = "fake-embedding-2"
    # Before the pass: no vector of the new model, keywords still work.
    assert not await search_pieces(
        async_session, org, "zzz", vector, 3, model="fake-embedding-2"
    )
    assert await search_pieces(
        async_session, org, "warranty", vector, 3, model="fake-embedding-2"
    )
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert pieces and all(p.embedding_model == "fake-embedding-2" for p in pieces)
    assert await search_pieces(
        async_session, org, "zzz", vector, 3, model="fake-embedding-2"
    )


async def test_another_workspace_never_hides_the_nearest_pieces(
    async_session, worker, s3, fake, one_row_pieces, monkeypatch
) -> None:
    """The vector index scans every workspace's pieces and gives up after a
    while: the workspace's own pieces are still found."""
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    one_row_pieces()
    other, org = uuid.uuid4(), uuid.uuid4()
    rows = "Part\n" + "\n".join(f"warranty W{i}" for i in range(200))
    await add_document(async_session, s3, other, rows.encode(), "text/csv")
    rows = "Part\n" + "\n".join(f"bracket B{i}" for i in range(10))
    await add_document(async_session, s3, org, rows.encode(), "text/csv")
    await worker.tick()
    for setting in (
        "hnsw.ef_search = 1",
        "hnsw.max_scan_tuples = 1",
        "enable_seqscan = off",
        "enable_bitmapscan = off",
        "enable_sort = off",
    ):
        await async_session.execute(text(f"SET LOCAL {setting}"))
    hits = await search_pieces(
        async_session, org, "zzz", fake.one("warranty"), 20, model="fake-embedding"
    )
    assert len(hits) == 10


async def test_embedding_pass_skips_workspaces_turned_off(
    async_session, worker, s3, fake
) -> None:
    org = uuid.uuid4()
    fake.fail = True
    await add_document(async_session, s3, org, b"# Hours\n\nOpen nine to five.\n")
    await worker.tick()
    await async_session.delete(await async_session.get(OrganizationKnowledge, org))
    await async_session.commit()
    fake.fail = False
    worker._embed_after = 0.0
    calls = fake.calls
    await worker.tick()
    assert fake.calls == calls
    assert all(p.embedding is None for p in await pieces_of(async_session, org))


async def test_no_embedding_api_means_keyword_search(
    async_session, session_factory, s3
) -> None:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    worker = KnowledgeIngestWorker(
        session_factory=scope, s3_factory=lambda: s3, embedder=lambda: None
    )
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    assert await worker.tick() == 1
    assert all(p.embedding is None for p in await pieces_of(async_session, org))
    hits = await search_pieces(async_session, org, "warranty purchase", None, 3)
    assert hits and "warranty" in hits[0].piece.text


async def test_vector_index_keeps_a_small_workspace_results(
    async_session, monkeypatch
) -> None:
    """The HNSW index filters after its scan; with many nearer pieces of
    another workspace, the small workspace still gets its own piece."""
    monkeypatch.setattr(settings, "hail_embedding_min_similarity", -1.0)
    fake = FakeEmbedder()
    big, small = uuid.uuid4(), uuid.uuid4()
    query = fake.one("warranty ten year purchase")
    rows = []
    for org, count, body in (
        (big, 300, "warranty ten year purchase"),
        # Shares a word with the question, so it is reachable in the graph,
        # but every piece of the other workspace is nearer.
        (small, 1, "warranty desk opening hours nine to five"),
    ):
        upload = FileUpload(
            id=uuid.uuid4(),
            organization_id=org,
            purpose="knowledge_document",
            filename="f.md",
            content_type="text/markdown",
            s3_key=f"k/{org}",
            size_bytes=1,
        )
        doc = KnowledgeDocument(
            organization_id=org,
            file_upload_id=upload.id,
            name="f.md",
            content_type="text/markdown",
            size_bytes=1,
            status="ready",
        )
        async_session.add(upload)
        await async_session.flush()
        async_session.add(doc)
        await async_session.flush()
        for i in range(count):
            vector = fake.one(f"{body} {i}" if org == big else body)
            rows.append(
                KnowledgePiece(
                    document_id=doc.id,
                    organization_id=org,
                    ordinal=i,
                    text=body,
                    embedding=vector_literal(vector),
                    embedding_model="fake-embedding",
                    terms="x",
                )
            )
    async_session.add_all(rows)
    await async_session.commit()
    # Make the planner use the HNSW index: no other way to the rows in
    # this transaction (rolled back below).
    await async_session.execute(text("DROP INDEX knowledge_pieces_org_idx"))
    await async_session.execute(text("SET LOCAL enable_seqscan = off"))
    await async_session.execute(text("SET LOCAL hnsw.ef_search = 10"))
    plan = await async_session.execute(
        text(
            "EXPLAIN SELECT id FROM knowledge_pieces WHERE organization_id = :o "
            "AND embedding_model = 'fake-embedding' ORDER BY embedding <=> "
            "CAST(:v AS halfvec(1536)) LIMIT 20"
        ),
        {"o": small, "v": vector_literal(query)},
    )
    assert "knowledge_pieces_embedding_idx" in "\n".join(r[0] for r in plan)
    hits = await search_pieces(
        async_session, small, "zzz", query, 3, model="fake-embedding"
    )
    assert [h.piece.text for h in hits] == ["warranty desk opening hours nine to five"]
    await async_session.rollback()


async def test_refused_piece_never_holds_up_the_others(
    async_session, worker, s3, fake, one_row_pieces
) -> None:
    """A batch the API refuses is sent again one piece at a time: the
    refused piece is skipped (keywords only), every other piece gets its
    vector, and no backoff starts."""
    one_row_pieces()
    org = uuid.uuid4()
    rows = "Part,Name\n" + "\n".join(f"P-{i},Item {i}" for i in range(5))
    await add_document(
        async_session, s3, org, (rows + "\nP-9,poison\n").encode(), "text/csv"
    )
    fake.refuse = "poison"
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert [p.embedding_model is None for p in pieces] == [False] * 5 + [True]
    assert worker._embed_after == 0.0
    calls = fake.calls
    await worker.tick()
    assert fake.calls == calls


def test_a_429_halves_the_batch_and_success_restores_it(worker) -> None:
    worker._back_off(EmbeddingUnavailable("HTTP 429", status=429), 100)
    assert worker._embed_batch == 50
    for _ in range(10):
        worker._back_off(
            EmbeddingUnavailable("HTTP 429", status=429, retry_after=59.0), 1
        )
    assert worker._embed_batch == ingest_module.EMBED_MIN_BATCH
    assert worker._embed_after - time.monotonic() == pytest.approx(59.0, abs=1.0)
    # Another failure never shrinks it.
    worker._embed_batch = 40
    worker._back_off(EmbeddingUnavailable("HTTP 503", status=503), 1)
    assert worker._embed_batch == 40


async def test_smaller_batches_after_a_429_until_it_passes(
    async_session, worker, s3, fake, one_row_pieces
) -> None:
    one_row_pieces()
    org = uuid.uuid4()
    rows = "Part\n" + "\n".join(f"P-{i}" for i in range(30))
    await add_document(async_session, s3, org, rows.encode(), "text/csv")
    worker._embed_batch = 10
    sizes: list[int] = []
    real = fake.embed

    async def counting(texts):
        sizes.append(len(texts))
        return await real(texts)

    fake.embed = counting
    await worker.tick()
    assert sizes[:2] == [10, 20]
    pieces = await pieces_of(async_session, org)
    assert all(p.embedding is not None for p in pieces)


def test_backoff_never_overflows(worker) -> None:
    worker._embed_failures = 5000
    worker._back_off(EmbeddingUnavailable("HTTP 401"), 1)
    assert worker._embed_after > 0


async def test_refused_everything_is_a_setting_error(
    async_session, worker, s3, fake, one_row_pieces
) -> None:
    """When the probe text is refused too (a bad key or width also answers
    400), nothing is skipped: the pass backs off and tries every piece
    later."""
    one_row_pieces()
    org = uuid.uuid4()
    rows = "Part,Name\n" + "\n".join(f"P-{i},Item {i}" for i in range(6))
    await add_document(async_session, s3, org, rows.encode(), "text/csv")
    fake.refuse = ""  # every text holds the empty string: all refused
    await worker.tick()
    assert worker._embed_after > 0
    pieces = await pieces_of(async_session, org)
    assert all(p.embedding_refused is None for p in pieces)
    # One batch request and the probe, not one per piece.
    assert fake.calls == 2
    fake.refuse = None
    worker._embed_after = 0.0
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert all(p.embedding_model == "fake-embedding" for p in pieces)


async def test_refused_first_pieces_never_stop_the_rest(
    async_session, worker, s3, fake, one_row_pieces
) -> None:
    """Refused pieces at the front of the queue are skipped; the rest get
    their vectors in the same pass."""
    one_row_pieces()
    org = uuid.uuid4()
    rows = "Part,Name\n" + "\n".join(
        f"P-{i},{'poison' if i < 4 else 'Item'} {i}" for i in range(8)
    )
    await add_document(async_session, s3, org, rows.encode(), "text/csv")
    fake.refuse = "poison"
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert [p.embedding_model is None for p in pieces] == [True] * 4 + [False] * 4
    assert worker._embed_after == 0.0
    marks = [p.embedding_refused for p in pieces]
    assert marks == ["fake-embedding"] * 4 + [None] * 4


async def test_one_workspace_refused_pieces_never_stop_another(
    async_session, worker, s3, fake
) -> None:
    """One workspace's pieces that the API refuses alone are marked and
    leave the queue; another workspace's pieces get their vectors in the
    same pass, and the refused ones are not sent again."""
    bad, good = uuid.uuid4(), uuid.uuid4()
    rows = "Part,Name\n" + "\n".join(f"P-{i},poison {i}" for i in range(120))
    await add_document(async_session, s3, bad, rows.encode(), "text/csv")
    await add_document(async_session, s3, good, NORTHGATE_MANUAL.encode())
    fake.refuse = "poison"
    await worker.tick()
    good_pieces = await pieces_of(async_session, good)
    assert good_pieces and all(p.embedding_model for p in good_pieces)
    bad_pieces = await pieces_of(async_session, bad)
    assert all(p.embedding_refused == "fake-embedding" for p in bad_pieces)
    assert worker._embed_after == 0.0
    calls = fake.calls
    await worker.tick()
    assert fake.calls == calls
    # Keywords still find the refused pieces.
    hits = await search_pieces(async_session, bad, "poison 7", None, 3)
    assert hits
    # A day later they are tried again; so does a new model.
    await async_session.execute(
        text(
            "UPDATE knowledge_pieces SET embedding_refused_at = now() - "
            "interval '2 days' WHERE organization_id = :o"
        ),
        {"o": bad},
    )
    await async_session.commit()
    calls = fake.calls
    before = {p.id: p.embedding_refused_at for p in await pieces_of(async_session, bad)}
    await worker.tick()
    assert fake.calls > calls
    again = await pieces_of(async_session, bad)
    assert all(p.embedding_refused_at > before[p.id] for p in again)
    # Refused again today: no request on the next tick.
    calls = fake.calls
    await worker.tick()
    assert fake.calls == calls
    fake.model, fake.refuse = "fake-embedding-2", None
    await worker.tick()
    assert all(p.embedding_model for p in await pieces_of(async_session, bad))


async def test_never_refused_pieces_go_before_refused_ones(
    async_session, worker, s3, fake, monkeypatch, one_row_pieces
) -> None:
    """In a workspace's turn, a piece this model refused a day ago comes
    after pieces never refused."""
    one_row_pieces()
    org = uuid.uuid4()
    rows = "Part,Name\nP-1,first\nP-2,second\n"
    await add_document(async_session, s3, org, rows.encode(), "text/csv")
    fake.fail = True
    await worker.tick()
    fake.fail = False
    worker._embed_after = 0.0
    first, second = await pieces_of(async_session, org)
    await async_session.execute(
        text(
            "UPDATE knowledge_pieces SET embedding_refused = 'fake-embedding', "
            "embedding_refused_at = now() - interval '2 days' WHERE id = :i"
        ),
        {"i": first.id},
    )
    await async_session.commit()
    monkeypatch.setattr(ingest_module, "BATCH", 1)
    monkeypatch.setattr(ingest_module, "EMBED_PER_TICK", 1)
    await worker.tick()
    first, second = await pieces_of(async_session, org)
    assert second.embedding is not None and first.embedding is None


async def test_live_data_counts_text_and_every_vector(
    async_session, session_factory, s3, fake
) -> None:
    """The cap counts each live piece's text plus one vector, whether the
    vector is written yet or not, and a model change never moves it: old
    vectors (dead rows) do not count."""
    embedder: dict = {"api": None}

    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    worker = KnowledgeIngestWorker(
        session_factory=scope,
        s3_factory=lambda: s3,
        embedder=lambda: embedder["api"],
    )
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    # Search words as stored: distinct, or "_" for a piece with none.
    expected = sum(
        text_module.piece_bytes(p.text, list(dict.fromkeys(terms(p.text))) or ["_"])
        for p in pieces
    )
    assert expected > sum(len(p.text.encode()) for p in pieces) + len(pieces) * (
        text_module.PIECE_VECTOR_BYTES
    )
    assert all(p.embedding is None for p in pieces)
    assert await knowledge_bytes(async_session) == expected
    embedder["api"] = fake
    await worker.tick()
    assert await knowledge_bytes(async_session) == expected
    fake.model = "fake-embedding-2"
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert all(p.embedding_model == "fake-embedding-2" for p in pieces)
    assert await knowledge_bytes(async_session) == expected


async def test_model_change_past_the_cap_completes(
    async_session, worker, s3, fake, monkeypatch
) -> None:
    """Replacing vectors never needs room: with the cap already passed, a
    model change still re-embeds every piece."""
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    monkeypatch.setattr(access_module, "GLOBAL_MAX_BYTES", 1)
    fake.model = "fake-embedding-2"
    await worker.tick()
    pieces = await pieces_of(async_session, org)
    assert pieces and all(p.embedding_model == "fake-embedding-2" for p in pieces)


async def test_new_pieces_past_the_live_cap_are_refused(
    async_session, worker, s3, fake, monkeypatch
) -> None:
    """A new file whose text and vectors would pass the live-data cap is
    refused, even with no embedding API set up."""
    org = uuid.uuid4()
    await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    used = await knowledge_bytes(async_session)
    # Room for a little text, not for another piece's vector.
    monkeypatch.setattr(
        access_module, "GLOBAL_MAX_BYTES", used + text_module.PIECE_VECTOR_BYTES
    )
    doc_id = await add_document(async_session, s3, org, b"Opening hours nine to five.")
    await worker.tick()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "failed" and doc.error == STORAGE_FULL
    # Reading the same document again leaves its own pieces out of the count.
    assert (
        await knowledge_bytes(
            async_session,
            excluding_document=(await pieces_of(async_session, org))[0].document_id,
        )
        == 0
    )


async def test_reading_a_document_again_at_the_cap_is_not_refused(
    async_session, worker, s3, monkeypatch
) -> None:
    """A document read again replaces its own pieces, so at the cap its
    earlier pieces are not counted twice."""
    org = uuid.uuid4()
    doc_id = await add_document(async_session, s3, org, NORTHGATE_MANUAL.encode())
    await worker.tick()
    monkeypatch.setattr(
        access_module, "GLOBAL_MAX_BYTES", await knowledge_bytes(async_session) + 1
    )
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status, doc.attempts, doc.claimed_at = "pending", 0, None
    await async_session.commit()
    assert await worker.tick() == 1
    await async_session.refresh(doc)
    assert doc.status == "ready"


async def test_cap_check_takes_the_global_lock(
    async_session, worker, s3, monkeypatch
) -> None:
    """The cap check runs under one lock for every workspace, so two
    stores never both take the last room."""
    calls: list[str] = []
    real_lock, real_full = ingest_module.key_lock, ingest_module.storage_full

    async def recording_lock(db, key):
        calls.append(f"lock:{key}")
        await real_lock(db, key)

    async def recording_full(db, **kwargs):
        calls.append("storage_full")
        return await real_full(db, **kwargs)

    monkeypatch.setattr(ingest_module, "key_lock", recording_lock)
    monkeypatch.setattr(ingest_module, "storage_full", recording_full)
    await add_document(async_session, s3, uuid.uuid4(), NORTHGATE_MANUAL.encode())
    await worker.tick()
    assert calls == ["lock:knowledge:global-cap", "storage_full"]


@pytest.mark.parametrize(("size", "at_once"), [(26 * 1024 * 1024, 1), (1000, 3)])
async def test_large_files_are_held_and_read_one_at_a_time(size, at_once) -> None:
    running = most = 0

    async def read() -> None:
        nonlocal running, most
        async with ingest_module.large_file_slot(size):
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1

    await asyncio.gather(*(read() for _ in range(3)))
    assert most == at_once


async def test_a_small_file_with_a_large_text_is_cut_in_the_large_file_slot(
    tmp_path, monkeypatch
) -> None:
    async def child(*_args, **_kwargs) -> dict:
        return {"parts": [], "part_count": 0}

    monkeypatch.setattr(ingest_module, "_run_child", child)
    text = tmp_path / "file.json"
    with text.open("wb") as file:
        file.truncate(ingest_module.LARGE_FILE_BYTES + 1)
    decoded = ingest_module.DecodedFile(str(text))
    async with ingest_module.large_file_slot(26 * 1024 * 1024):
        with pytest.raises(TimeoutError):
            await ingest_module.cut_file(decoded, name="a.xlsx", wait_s=0.01)
        # A large file's reader holds the slot already: its cut does not wait.
        held = ingest_module.DecodedFile(str(text), large=True)
        await ingest_module.cut_file(held, name="a.xlsx", wait_s=0.01)
    await ingest_module.cut_file(decoded, name="a.xlsx", wait_s=0.01)


def test_tags_that_fail_leave_the_pieces(tmp_path, monkeypatch) -> None:
    def broken(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(cut_module, "tag_parts", broken)
    decoded = {"blocks": [{"t": "Hello there."}]}
    pieces = str(tmp_path / "pieces")
    job = cut_module.Job(pieces_path=pieces, max_pieces=10, tags="first")
    out = cut_module.cut(decoded, job)
    assert out["pieces"] == 1 and out["parts"] == []
    assert out["tags_error"] == "MemoryError"
    # Asked for tags alone, the failure is named the same way.
    out = cut_module.cut(decoded, cut_module.Job(tags="full"))
    assert out == {"tags_error": "MemoryError", "part_count": 0, "parts": []}


@pytest.mark.parametrize(
    ("child", "raised"),
    [
        (ValueError("killed"), ingest_module.PartsNotMade),
        (b'{"tags_error": "MemoryError", "part_count": 0, "parts": []}', None),
        (b'{"tags_error": "TooManyValues", "part_count": 0, "parts": []}', None),
        (b'{"tags_error": "KeyError", "part_count": 0, "parts": []}', RuntimeError),
    ],
)
async def test_tag_parts_that_cannot_be_made_are_not_an_unreadable_file(
    tmp_path, monkeypatch, child, raised
) -> None:
    async def run(*_args, **_kwargs) -> bytes:
        if isinstance(child, Exception):
            raise child
        return child

    monkeypatch.setattr(ingest_module, "run_isolated", run)
    text = tmp_path / "file.json"
    text.write_text("{}")
    decoded = ingest_module.DecodedFile(str(text))
    # The whole-file tag search asks for the parts alone.
    with pytest.raises(raised or ingest_module.PartsNotMade):
        await ingest_module.cut_file(decoded, name="a.xlsx", tags="full")
    # The worker asks for the pieces: a killed child fails the file, and
    # parts that failed leave the pieces.
    if isinstance(child, Exception):
        with pytest.raises(ingest_module.FileRefused) as refused:
            await ingest_module.cut_file(decoded, name="a.xlsx", max_pieces=10)
        assert not isinstance(refused.value, ingest_module.PartsNotMade)
    else:
        cut = await ingest_module.cut_file(decoded, name="a.xlsx", max_pieces=10)
        assert cut.parts == []


async def test_a_request_does_not_wait_long_for_the_large_file_slot() -> None:
    size = 26 * 1024 * 1024
    async with ingest_module.large_file_slot(size):
        with pytest.raises(TimeoutError):
            async with ingest_module.large_file_slot(size, 0.01):
                raise AssertionError("two large files at once")
    async with ingest_module.large_file_slot(size, 0.01):
        pass
