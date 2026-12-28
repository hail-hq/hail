"""Knowledge documents may be ``held``: added before the workspace has the
knowledge base, stored but not read until it does.

``released_at`` is when a held document went to the ingest queue: the
"not read in time" clock starts there, not at ``created_at``, so a file
held for days is not failed the moment it is let in.

No new table: a held file is the same record as any other knowledge
document (``knowledge_documents``), only in an earlier state. The held
index serves the worker's release step and the 30-day delete of held files.

Revision ID: 0121
Revises: 0120
Create Date: 2026-12-26 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0121"
down_revision: str | None = "0120"
branch_labels = None
depends_on = None

_NAME = "knowledge_documents_status_check"


def upgrade() -> None:
    op.add_column(
        "knowledge_documents",
        sa.Column("released_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.drop_constraint(_NAME, "knowledge_documents", type_="check")
    op.create_check_constraint(
        _NAME,
        "knowledge_documents",
        "status IN ('held', 'pending', 'processing', 'ready', 'failed')",
    )
    op.create_index(
        "knowledge_documents_held_idx",
        "knowledge_documents",
        ["organization_id", "created_at"],
        postgresql_where=sa.text("status = 'held'"),
    )


def downgrade() -> None:
    # A held file cannot stay under the old rule: it goes back to the queue,
    # where the worker reads it once the knowledge base is on.
    op.drop_index("knowledge_documents_held_idx", table_name="knowledge_documents")
    op.execute(
        "UPDATE knowledge_documents SET status = 'pending' WHERE status = 'held'"
    )
    op.drop_constraint(_NAME, "knowledge_documents", type_="check")
    op.create_check_constraint(
        _NAME,
        "knowledge_documents",
        "status IN ('pending', 'processing', 'ready', 'failed')",
    )
    op.drop_column("knowledge_documents", "released_at")
