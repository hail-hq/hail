"""An agent answers from the workspace's documents unless someone turns it
off: ``agents.knowledge`` defaults to TRUE.

Uploading documents is the action that says "answer from these", so an
agent nobody switched should use them as soon as they are read. Existing
agents in a workspace with no knowledge document yet get the new default
(their FALSE was only the old default: nothing could be answered from).
Agents in a workspace that already has documents keep their value, which
may have been set by hand.

A call is priced for documents only when the workspace has a ready
document (``hailhq.core.knowledge.access.agents_use_knowledge``), so the
new default changes nothing for a workspace without documents.

No new table or column: the switch stays on ``agents``.

Revision ID: 0122
Revises: 0121
Create Date: 2026-12-27 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0122"
down_revision: str | None = "0121"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("agents", "knowledge", server_default=sa.text("TRUE"))
    op.execute("""
        UPDATE agents SET knowledge = TRUE
        WHERE knowledge IS FALSE
          AND NOT EXISTS (
            SELECT 1 FROM knowledge_documents d
            WHERE d.organization_id = agents.organization_id
          )
        """)


def downgrade() -> None:
    op.alter_column("agents", "knowledge", server_default=sa.text("FALSE"))
