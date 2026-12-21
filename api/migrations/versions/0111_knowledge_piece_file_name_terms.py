"""A knowledge piece's search words include its file's name.

``knowledge_pieces.terms`` held the words of the piece's text only. New
pieces now get their file name's words too (``piece_terms``); this
rewrites the words of the pieces stored before, from their text and their
document's name. The text and the vectors stay as they are.

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-21 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from hailhq.core.knowledge.text import piece_terms

revision: str = "0111"
down_revision: str | None = "0110"
branch_labels = None
depends_on = None

_BATCH = 500


def upgrade() -> None:
    bind = op.get_bind()
    last = None
    while True:
        rows = bind.execute(
            sa.text("""
                SELECT p.id, p.text, d.name
                FROM knowledge_pieces p
                JOIN knowledge_documents d ON d.id = p.document_id
                WHERE CAST(:last AS uuid) IS NULL OR p.id > CAST(:last AS uuid)
                ORDER BY p.id
                LIMIT :batch
                """),
            {"last": last, "batch": _BATCH},
        ).all()
        if not rows:
            return
        bind.execute(
            sa.text("""
                UPDATE knowledge_pieces
                SET terms = array_to_tsvector(CAST(:terms AS text[]))
                WHERE id = :id
                """),
            [
                {
                    "id": r.id,
                    "terms": list(dict.fromkeys(piece_terms(r.name, r.text))) or ["_"],
                }
                for r in rows
            ],
        )
        last = str(rows[-1].id)


def downgrade() -> None:
    # The words with the file name find what the words without it find:
    # nothing to undo.
    pass
