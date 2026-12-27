"""An agent answers from the workspace's documents unless someone turns it
off: ``agents.knowledge`` defaults to TRUE.

Uploading documents is the action that says "answer from these", so an
agent nobody switched should use them as soon as they are read. Existing
agents get the new default in a workspace that never had the knowledge
base: no knowledge base row, no paid plan ever (a plan with an allowance
row, or Enterprise: a checkout never paid does not count), nothing read
(files added before a plan are held, with no pieces). There the switch never had an
effect, and the console shows it only once the knowledge base is on, so
its FALSE is the old default. Agents in a workspace that has or had the
knowledge base keep their value, which may have been set by hand.

A call is priced for documents only when the workspace has pieces to
answer from (``hailhq.core.knowledge.access.agents_use_knowledge``), so
the new default changes nothing for a workspace without them.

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
            SELECT 1 FROM knowledge_pieces p
            WHERE p.organization_id = agents.organization_id
          )
          AND NOT EXISTS (
            SELECT 1 FROM organization_knowledge k
            WHERE k.organization_id = agents.organization_id
          )
          AND NOT EXISTS (
            SELECT 1 FROM organization_plans o
            WHERE o.organization_id = agents.organization_id
              AND (
                o.tier = 'enterprise'
                OR EXISTS (
                  SELECT 1 FROM plan_allowances a WHERE a.plan_id = o.id
                )
              )
          )
        """)


def downgrade() -> None:
    op.alter_column("agents", "knowledge", server_default=sa.text("FALSE"))
