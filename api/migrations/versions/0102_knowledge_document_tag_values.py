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

Existing rows keep ``is_manual``; each gets an id. The foreign keys, the
manual-clear CHECK and ``knowledge_document_tags_value_idx`` stay as they
are.

Tag values now count a run of spaces of any kind as one plain space
(``hailhq.core.knowledge.tags.check_tag_value``). Existing values are
saved again that way (``_brand_value`` and ``_brand_key``, the same rules
as ``check_tag_value`` and ``tag_key`` for a brand, copied here so this
migration never changes when the app code does). Values that now share a
key become one: the first saved spelling of the key stays, and documents
point at it. Only ``brand`` rows exist before this migration.

Downgrade removes serial ID tags (the old schema knew only brands), then
keeps one row per document and type (a manual row first, then the first
value by key) so the old key can be built again. Values saved again stay
as they are.

Revision ID: 0102
Revises: 0101
"""

from __future__ import annotations

from unicodedata import normalize

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels = None
depends_on = None


def _brand_value(value: str) -> str:
    return " ".join(value.split())


def _brand_key(value: str) -> str:
    return normalize("NFC", normalize("NFD", value).casefold())


def _save_values_again() -> None:
    """Each brand value with single plain spaces and its key from that."""
    conn = op.get_bind()
    rows = conn.execute(sa.text("""
        SELECT organization_id, type, value_key, value
          FROM knowledge_tag_values
         WHERE type = 'brand'
         ORDER BY organization_id, value_key
    """)).all()
    keys = {(org, key) for org, _, key, _ in rows}
    for org, tag_type, old_key, value in rows:
        new_value = _brand_value(value)
        new_key = _brand_key(new_value)
        if not new_value or not new_key:
            continue
        if new_key == old_key:
            if new_value != value:
                conn.execute(
                    sa.text("""
                        UPDATE knowledge_tag_values SET value = :value
                         WHERE organization_id = :org AND type = :type
                           AND value_key = :key
                    """),
                    {"value": new_value, "org": org, "type": tag_type, "key": old_key},
                )
            continue
        params = {"org": org, "type": tag_type, "old": old_key, "new": new_key}
        if (org, new_key) not in keys:
            conn.execute(
                sa.text("""
                    INSERT INTO knowledge_tag_values
                        (organization_id, type, value_key, value)
                    VALUES (:org, :type, :new, :value)
                """),
                {**params, "value": new_value},
            )
            keys.add((org, new_key))
        # A document holding both spellings keeps one row (manual if
        # either was).
        conn.execute(
            sa.text("""
                UPDATE knowledge_document_tags kept
                   SET is_manual = kept.is_manual OR dropped.is_manual
                  FROM knowledge_document_tags dropped
                 WHERE kept.organization_id = :org AND kept.type = :type
                   AND kept.value_key = :new
                   AND dropped.organization_id = :org AND dropped.type = :type
                   AND dropped.value_key = :old
                   AND dropped.document_id = kept.document_id
            """),
            params,
        )
        conn.execute(
            sa.text("""
                DELETE FROM knowledge_document_tags dropped
                 USING knowledge_document_tags kept
                 WHERE dropped.organization_id = :org AND dropped.type = :type
                   AND dropped.value_key = :old
                   AND kept.organization_id = :org AND kept.type = :type
                   AND kept.value_key = :new
                   AND kept.document_id = dropped.document_id
            """),
            params,
        )
        conn.execute(
            sa.text("""
                UPDATE knowledge_document_tags SET value_key = :new
                 WHERE organization_id = :org AND type = :type
                   AND value_key = :old
            """),
            params,
        )
        conn.execute(
            sa.text("""
                DELETE FROM knowledge_tag_values
                 WHERE organization_id = :org AND type = :type
                   AND value_key = :old
            """),
            params,
        )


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
    _save_values_again()


def downgrade() -> None:
    op.execute("DELETE FROM knowledge_document_tags WHERE type <> 'brand'")
    op.execute("DELETE FROM knowledge_tag_values WHERE type <> 'brand'")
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
