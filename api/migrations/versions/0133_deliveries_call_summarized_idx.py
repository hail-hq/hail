"""Index ``call.summarized`` deliveries by their call.

Clearing a call's transcript (``hailhq.core.transcripts``) reads and clears
the ``call.summarized`` deliveries of that call. ``webhook_deliveries`` had no
index on ``event_id``, so each cleared call would read the whole table.

Built CONCURRENTLY so deliveries keep writing while it builds. That cannot
run in a transaction, hence the autocommit block. It is its own revision so a
failed build cannot leave 0132's index without its stamp.

Revision ID: 0133
Revises: 0132
Create Date: 2027-01-02 00:00:00.000000

"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision: str = "0133"
down_revision: str | None = "0132"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "webhook_deliveries_call_summarized_idx",
            "webhook_deliveries",
            ["event_id"],
            postgresql_where=text("event_type = 'call.summarized'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "webhook_deliveries_call_summarized_idx",
            table_name="webhook_deliveries",
            postgresql_concurrently=True,
        )
