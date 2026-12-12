"""A new call flow shows the caller's number on the phones it rings.

Only the column default changes: flows saved before keep their value.
No table is added or removed.

Revision ID: 0106
Revises: 0105
"""

from __future__ import annotations

from alembic import op

revision: str = "0106"
down_revision: str | None = "0105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE call_flows ALTER COLUMN show_caller_number SET DEFAULT true"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE call_flows ALTER COLUMN show_caller_number SET DEFAULT false"
    )
