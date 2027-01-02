"""A workspace chooses whether call transcripts and summaries are kept, and
for how long.

Two columns on ``organization_call_settings``, next to the two recording
has: ``transcript_enabled`` (true on every existing row: kept, as before;
false clears them when each call ends) and ``transcript_retention_days``
(7, 30 or 365 days; NULL, the value of every existing row, keeps them while
the account is open).

The recording period gets the same meaning for NULL: kept while the account
is open. Until now NULL meant the server's period, so every row that holds
it gets that period written out, and a row saved without the column gets 30
days. No workspace's period changes.

A call carries its own value in ``calls.metadata`` from its start. The
indexes the sweep reads (``hailhq.core.transcripts``) are built in 0132 and
0133.

Revision ID: 0131
Revises: 0130
Create Date: 2027-01-02 00:00:00.000000

"""

from __future__ import annotations

from alembic import op
from hailhq.core.config import settings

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

    # The server's period is 7, 30 or 365 (checked when settings load).
    days = int(settings.hail_recording_retention_days)
    op.execute(
        "UPDATE organization_call_settings "
        f"SET recording_retention_days = {days} "
        "WHERE recording_retention_days IS NULL"
    )
    op.execute(
        "ALTER TABLE organization_call_settings "
        "ALTER COLUMN recording_retention_days SET DEFAULT 30"
    )


def downgrade() -> None:
    # Rows keep the period written out above. One that holds NULL since then
    # (kept while the account is open) reads as the server's period again.
    op.execute(
        "ALTER TABLE organization_call_settings "
        "ALTER COLUMN recording_retention_days DROP DEFAULT"
    )
    op.execute(
        "ALTER TABLE organization_call_settings "
        "DROP COLUMN transcript_retention_days, "
        "DROP COLUMN transcript_enabled"
    )
