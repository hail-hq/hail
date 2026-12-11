"""A new call flow shows the caller's number on the phones it rings.

Only the column default changes: flows saved before keep their value.
No table is added or removed.

Revision ID: 0105
Revises: 0104
"""

from __future__ import annotations

from alembic import op

revision: str = "0105"
down_revision: str | None = "0104"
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
