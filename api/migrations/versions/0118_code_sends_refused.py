"""Phone check codes the carrier refused: kept, and counted apart.

A code text the carrier refuses uses up none of the limits on codes that
were sent, but each one costs a carrier request. ``free_code_sends``
already holds one row per code, so those keep their row with ``refused``
set instead of losing it, and have limits of their own.

Also indexes the code calls of workspaces trying Hail: the count of the
pool lines they hold runs across every workspace (``trial_code_line_free``
in hailhq.core.phone_checks). Built CONCURRENTLY so calls keep writing
while it builds; that cannot run in a transaction, hence the autocommit
block.

Revision ID: 0118
Revises: 0117
Create Date: 2026-12-24 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

revision: str = "0118"
down_revision: str | None = "0117"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The autocommit block below commits this column first: a run that then
    # fails must not stop the next one here.
    op.add_column(
        "free_code_sends",
        sa.Column("refused", sa.Boolean(), nullable=False, server_default=sa.false()),
        if_not_exists=True,
    )
    with op.get_context().autocommit_block():
        # A failed earlier run can leave the index behind, maybe INVALID.
        op.drop_index(
            "calls_phone_check_trial_idx",
            table_name="calls",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.create_index(
            "calls_phone_check_trial_idx",
            "calls",
            ["status"],
            postgresql_where=text("metadata ? 'phone_check_trial'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    # First, in env.py's transaction and under its timeouts: an autocommit
    # block ends that transaction. Without the column these rows would count
    # as sent codes.
    op.execute("DELETE FROM free_code_sends WHERE refused")
    op.drop_column("free_code_sends", "refused")
    with op.get_context().autocommit_block():
        op.drop_index(
            "calls_phone_check_trial_idx",
            table_name="calls",
            postgresql_concurrently=True,
            if_exists=True,
        )
