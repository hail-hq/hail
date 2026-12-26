"""An agent's calls answer in the caller's language when they speak another
one: ``agents.follow_caller_language``.

It is a setting of the agent, like ``agents.ai_disclosure``, so it is a
column on ``agents``. Default true: every existing agent follows the
caller, and a customer turns it off for an agent whose calls must stay in
one language. Before, every call stayed in its one configured language.

Revision ID: 0120
Revises: 0117
Create Date: 2026-12-25 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0120"
down_revision: str | None = "0117"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agents ADD COLUMN follow_caller_language BOOLEAN NOT NULL "
        "DEFAULT TRUE"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN follow_caller_language")
