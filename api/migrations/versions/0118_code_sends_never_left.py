"""Phone check codes that never left: kept, and counted apart.

A code the carrier refuses, or a call that fails before it rings, uses up
none of the limits on codes that were sent, but each one can cost a carrier
request. ``free_code_sends`` already holds one row per code, so those keep
their row with ``never_left`` set instead of losing it, and have limits of
their own.

Revision ID: 0118
Revises: 0116
Create Date: 2026-12-24 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0118"
down_revision: str | None = "0116"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "free_code_sends",
        sa.Column(
            "never_left", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    # Without the column these rows would count as sent codes.
    op.execute("DELETE FROM free_code_sends WHERE never_left")
    op.drop_column("free_code_sends", "never_left")
