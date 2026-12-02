"""Queue Excel documents stored before Excel files were read.

Before this release an Excel upload was stored for viewing only: status
``ready`` with no pieces. Hail now reads Excel files, so those documents go
back to ``pending`` and the ingest worker reads them like a new upload.
Only Excel documents with no pieces are touched. They keep their upload
date: the worker's stale check counts from ``updated_at`` when that is
later, and this sets it to now. No schema change.

Downgrade does nothing: the documents keep whatever the worker wrote.

Revision ID: 0101
Revises: 0100
"""

from __future__ import annotations

from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels = None
depends_on = None

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def upgrade() -> None:
    op.execute(f"""
        UPDATE knowledge_documents
           SET status = 'pending', attempts = 0, error = NULL,
               claimed_at = NULL, updated_at = now()
         WHERE content_type = '{XLSX}'
           AND status = 'ready'
           AND piece_count = 0
    """)


def downgrade() -> None:
    pass
