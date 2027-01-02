"""A workspace chooses whether call transcripts and summaries are kept, and
for how long.

Two columns on ``organization_call_settings``, next to the two recording
has: ``transcript_enabled`` (true on every existing row: kept, as before;
false clears them when each call ends) and ``transcript_retention_days``
(7, 30 or 365 days; NULL, the value of every existing row, keeps them while
the account is open).

A call carries its own value in ``calls.metadata`` from its start. The
indexes the sweep reads (``hailhq.core.transcripts``) are built in 0132 and
0133.

Revision ID: 0131
Revises: 0130
Create Date: 2027-01-02 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0131"
down_revision: str | None = "0130"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE organization_call_settings "
        "ADD COLUMN transcript_enabled BOOLEAN NOT NULL DEFAULT TRUE, "
        "ADD COLUMN transcript_retention_days INTEGER "
        "CONSTRAINT organization_transcript_retention_days_check "
        "CHECK (transcript_retention_days IS NULL "
        "OR transcript_retention_days IN (7, 30, 365))"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE organization_call_settings "
        "DROP COLUMN transcript_retention_days, "
        "DROP COLUMN transcript_enabled"
    )
