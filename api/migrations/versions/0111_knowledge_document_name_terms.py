"""A knowledge document keeps its file name's search words:
``knowledge_documents.name_terms``.

The keyword search counts them once per document (a long list's name
stays rare), so they belong to the document, not to its pieces. Stored
documents get theirs from their name here; the ingest worker sets them for
every document it makes ready.

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import TSVECTOR

# The words come from the same function as at upload; SQL has no parser
# that splits names into Hail's search words (IDs, bigrams).
from hailhq.core.knowledge.text import name_terms

revision: str = "0111"
down_revision: str | None = "0110"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "knowledge_documents", sa.Column("name_terms", TSVECTOR(), nullable=True)
    )
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, name FROM knowledge_documents")
    ).all()
    if rows:
        bind.execute(
            sa.text("""
                UPDATE knowledge_documents
                SET name_terms = array_to_tsvector(CAST(:terms AS text[]))
                WHERE id = :id
                """),
            [{"id": r.id, "terms": name_terms(r.name) or ["_"]} for r in rows],
        )


def downgrade() -> None:
    op.drop_column("knowledge_documents", "name_terms")
