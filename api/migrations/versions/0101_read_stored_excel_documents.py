"""Queue Excel documents stored before Excel files were read.

Before this release an Excel upload was stored for viewing only: status
``ready`` with no pieces. Hail now reads Excel files, so those documents go
back to ``pending`` and the ingest worker reads them like a new upload.
Only Excel documents with no pieces, in a workspace whose knowledge base is
on, are touched (elsewhere the worker would refuse them and a viewable file
would turn failed). Their ``created_at`` is
set to now: the worker fails a pending document older than a day and reads
the oldest first, so an old date would fail them at once. The documents
list then shows them as added today. No schema change.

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
               claimed_at = NULL, created_at = now(), updated_at = now()
         WHERE content_type = '{XLSX}'
           AND status = 'ready'
           AND piece_count = 0
           AND organization_id IN (SELECT organization_id FROM organization_knowledge)
    """)


def downgrade() -> None:
    pass
