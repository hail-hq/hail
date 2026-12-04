"""Let a document hold several values of one tag type.

Tables checked: ``knowledge_document_tags`` already holds a document's tag
assignments and ``knowledge_tag_values`` the workspace's values (a new
type such as ``serial_id`` fits its type CHECK), so no new table.
``knowledge_documents`` gets no column: tagging keeps no job state.

``knowledge_document_tags`` was keyed on (organization_id, document_id,
type): one value per type. Now:

* ``id`` (a new uuid) is the primary key. A key cannot be on
  ``value_key``, which is null on a "cleared" row.
* ``knowledge_document_tags_value_uq``: a value once per document and type.
  Not partial: null keys never clash in it, and it also serves every
  lookup of one document's tags (and the delete cascade).
* ``knowledge_document_tags_cleared_uq`` (partial, ``value_key IS NULL``):
  at most one cleared row per document and type.

Existing rows keep their values and ``is_manual``; each gets an id. The
foreign keys, the manual-clear CHECK and ``knowledge_document_tags_value_idx``
stay as they are.

Downgrade keeps one row per document and type (a manual row first, then
the first value by key) so the old key can be built again.

Revision ID: 0102
Revises: 0101
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "knowledge_document_tags",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
    )
    op.drop_constraint(
        "knowledge_document_tags_pkey", "knowledge_document_tags", type_="primary"
    )
    op.create_primary_key(
        "knowledge_document_tags_pkey", "knowledge_document_tags", ["id"]
    )
    op.create_index(
        "knowledge_document_tags_value_uq",
        "knowledge_document_tags",
        ["organization_id", "document_id", "type", "value_key"],
        unique=True,
    )
    op.create_index(
        "knowledge_document_tags_cleared_uq",
        "knowledge_document_tags",
        ["organization_id", "document_id", "type"],
        unique=True,
        postgresql_where=sa.text("value_key IS NULL"),
    )


def downgrade() -> None:
    op.execute("""
        DELETE FROM knowledge_document_tags t
         USING (
            SELECT id, row_number() OVER (
                PARTITION BY organization_id, document_id, type
                ORDER BY is_manual DESC, value_key NULLS FIRST, id
            ) AS n
              FROM knowledge_document_tags
         ) ranked
         WHERE t.id = ranked.id AND ranked.n > 1
    """)
    op.execute("""
        DELETE FROM knowledge_tag_values v
         WHERE NOT EXISTS (
            SELECT 1 FROM knowledge_document_tags t
             WHERE t.organization_id = v.organization_id
               AND t.type = v.type
               AND t.value_key = v.value_key
         )
    """)
    op.drop_index("knowledge_document_tags_cleared_uq", "knowledge_document_tags")
    op.drop_index("knowledge_document_tags_value_uq", "knowledge_document_tags")
    op.drop_constraint(
        "knowledge_document_tags_pkey", "knowledge_document_tags", type_="primary"
    )
    op.drop_column("knowledge_document_tags", "id")
    op.create_primary_key(
        "knowledge_document_tags_pkey",
        "knowledge_document_tags",
        ["organization_id", "document_id", "type"],
    )
