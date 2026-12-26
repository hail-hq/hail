"""An agent setting decides whether calls it places leave a voicemail:
``agents.leave_voicemail``.

When a call Hail places reaches a voicemail box, the agent leaves one short
message after the tone, or Hail hangs up without one. Before, the agent's
free-text instructions decided this, so a voicemail depended on how the
instructions were worded. Now it is a switch on the agent, on by default.
Existing agents get the default through ``server_default``.

Tables checked: it is a setting of one agent, like ``agents.ai_disclosure``
and ``agents.knowledge``, so it is a column on ``agents``.

Revision ID: 0121
Revises: 0120
Create Date: 2026-12-25 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0121"
down_revision: str | None = "0120"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agents ADD COLUMN leave_voicemail BOOLEAN NOT NULL DEFAULT TRUE"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN leave_voicemail")
