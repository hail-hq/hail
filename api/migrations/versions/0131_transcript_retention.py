"""A workspace chooses how long call transcripts and summaries are kept.

``organization_call_settings.transcript_retention_days``, next to
``recording_retention_days``: 0 (cleared when the call ends), 7, 30 or 365
days. NULL, the value of every existing row, keeps them while the account is
open, as before.

A call carries its own value in ``calls.metadata`` from its start. The
partial index lets the sweep (``hailhq.core.transcripts``) read only the
calls that carry one and are not cleared yet.

Revision ID: 0131
Revises: 0130
Create Date: 2027-01-02 00:00:00.000000

"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision: str = "0131"
down_revision: str | None = "0130"
branch_labels = None
depends_on = None

_DUE = (
    "metadata ? 'transcript_retention_days' "
    "AND NOT (metadata ? 'transcript_erased_at')"
)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE organization_call_settings "
        "ADD COLUMN transcript_retention_days INTEGER "
        "CONSTRAINT organization_transcript_retention_days_check "
        "CHECK (transcript_retention_days IN (0, 7, 30, 365))"
    )
    # Built CONCURRENTLY so calls keep writing while it builds. That cannot
    # run in a transaction, hence the autocommit block.
    with op.get_context().autocommit_block():
        op.create_index(
            "calls_transcript_due_idx",
            "calls",
            ["ended_at"],
            postgresql_where=text(_DUE),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "calls_transcript_due_idx",
            table_name="calls",
            postgresql_concurrently=True,
        )
    op.execute(
        "ALTER TABLE organization_call_settings DROP COLUMN transcript_retention_days"
    )
