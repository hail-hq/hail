"""Calls stay in their configured language unless someone turns following on:
``agents.follow_caller_language`` defaults to FALSE, and the workspace gets
``organization_call_settings.follow_caller_language`` for calls without an
agent.

Following the caller makes speech recognition listen for every language at
once, and it then hears some words of the configured language as another
language: the call switches language when the person never did. A call in
one language hears it better, so that is the default.

Every existing agent goes back to FALSE. The column defaulted to TRUE for
every agent since it was added, and no row shows which agents someone
turned on by hand. A customer who wants it turns it on again.

The workspace switch is a column on ``organization_call_settings``: that
table already holds the workspace's call behaviour (recording, time limit,
AI line). No new table.

Downgrade restores the TRUE default and drops the workspace column; it does
not restore the agents' earlier values.

Revision ID: 0126
Revises: 0125
Create Date: 2026-12-28 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0126"
down_revision: str | None = "0125"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("agents", "follow_caller_language", server_default=sa.text("FALSE"))
    op.execute(
        "UPDATE agents SET follow_caller_language = FALSE "
        "WHERE follow_caller_language IS TRUE"
    )
    op.execute(
        "ALTER TABLE organization_call_settings ADD COLUMN follow_caller_language "
        "BOOLEAN NOT NULL DEFAULT FALSE"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE organization_call_settings DROP COLUMN follow_caller_language"
    )
    op.alter_column("agents", "follow_caller_language", server_default=sa.text("TRUE"))
