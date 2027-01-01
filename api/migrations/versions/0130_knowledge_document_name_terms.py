"""A knowledge document keeps its file name's search words:
``knowledge_documents.name_terms``.

The keyword search counts them once per document (a long list's name
stays rare), so they belong to the document, not to its pieces. The ingest
worker sets them for every document it makes ready, and on its first tick
fills every stored document still without them: only Python splits names
into Hail's search words (IDs, bigrams), and a migration importing app code
would break a fresh ``alembic upgrade head`` once that code changes.

Revision ID: 0130
Revises: 0129
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import TSVECTOR

revision: str = "0130"
down_revision: str | None = "0129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "knowledge_documents", sa.Column("name_terms", TSVECTOR(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("knowledge_documents", "name_terms")
