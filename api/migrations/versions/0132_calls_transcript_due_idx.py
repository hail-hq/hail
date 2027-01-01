"""Index the calls whose transcript is still to be cleared.

The sweep (``hailhq.core.transcripts``) reads the calls that carry
``transcript_retention_days`` in ``calls.metadata`` and are not cleared yet,
one choice of days at a time. The index holds the stored value, then the
call's end, so each read stops at the calls whose days have passed and never
walks the calls that are still kept.

Built CONCURRENTLY so calls keep writing while it builds. That cannot run in
a transaction, hence the autocommit block. It is its own revision so a failed
build cannot leave 0131's column without its stamp.

Revision ID: 0132
Revises: 0131
Create Date: 2027-01-02 00:00:00.000000

"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision: str = "0132"
down_revision: str | None = "0131"
branch_labels = None
depends_on = None

_DUE = (
    "metadata ? 'transcript_retention_days' "
    "AND NOT (metadata ? 'transcript_erased_at')"
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "calls_transcript_due_idx",
            "calls",
            [text("(metadata -> 'transcript_retention_days')"), "ended_at"],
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
