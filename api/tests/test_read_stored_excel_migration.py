import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

pytestmark = pytest.mark.recreate_schema

spec = importlib.util.spec_from_file_location(
    "read_stored_excel_migration",
    Path(__file__).parents[1]
    / "migrations/versions/0101_read_stored_excel_documents.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)

XLSX = migration.XLSX


async def _document(connection, org, content_type, status, pieces) -> uuid.UUID:
    upload = uuid.uuid4()
    await connection.execute(
        text(
            "INSERT INTO file_uploads (id, organization_id, purpose, filename, "
            "content_type, s3_key, token_hash) VALUES (:id, :org, "
            "'knowledge_document', 'f', :ct, :key, :tok)"
        ),
        {
            "id": upload,
            "org": org,
            "ct": content_type,
            "key": f"k/{upload}",
            "tok": str(upload),
        },
    )
    doc = uuid.uuid4()
    await connection.execute(
        text(
            "INSERT INTO knowledge_documents (id, organization_id, file_upload_id, "
            "name, content_type, size_bytes, status, piece_count, attempts, error, "
            "created_at, updated_at) "
            "VALUES (:id, :org, :up, 'f', :ct, 10, :st, :pc, 2, 'old error', now() - interval '7 days', "
            "now() - interval '7 days')"
            # Stored a week ago: the worker's stale check must not fail it.
        ),
        {
            "id": doc,
            "org": org,
            "up": upload,
            "ct": content_type,
            "st": status,
            "pc": pieces,
        },
    )
    return doc


async def test_only_unread_excel_documents_are_queued(db, monkeypatch):
    org = uuid.uuid4()
    off = uuid.uuid4()
    async with db.begin() as connection:
        await connection.execute(
            text("INSERT INTO organization_knowledge (organization_id) VALUES (:o)"),
            {"o": org},
        )
        unread = await _document(connection, org, XLSX, "ready", 0)
        # A workspace with the knowledge base off keeps its file viewable.
        elsewhere = await _document(connection, off, XLSX, "ready", 0)
        read = await _document(connection, org, XLSX, "ready", 12)
        csv = await _document(connection, org, "text/csv", "ready", 0)

        def go(sync):
            monkeypatch.setattr(
                migration, "op", Operations(MigrationContext.configure(sync))
            )
            migration.upgrade()

        await connection.run_sync(go)
        rows = {
            r.id: (r.status, r.attempts, r.error, r.fresh)
            for r in await connection.execute(
                text(
                    "SELECT id, status, attempts, error, "
                    "created_at > now() - interval '1 hour' AS fresh "
                    "FROM knowledge_documents"
                )
            )
        }
    assert rows[unread] == ("pending", 0, None, True)
    assert rows[read] == ("ready", 2, "old error", False)
    assert rows[csv] == ("ready", 2, "old error", False)
    assert rows[elsewhere] == ("ready", 2, "old error", False)
