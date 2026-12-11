"""Index the open forward legs, so loop guard 2 stays fast.

Before each forward ring dial, ``phone_on_live_forward`` looks for an open
``forward`` leg to the target's phone in ``call_legs``. Without an index,
that lookup reads the whole table, and the table grows with every call.
The partial index holds only the open forward legs, so it stays small.

No table is added or removed.

Revision ID: 0106
Revises: 0105
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0106"
down_revision: str | None = "0105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "call_legs_live_forward_idx",
        "call_legs",
        ["to_e164"],
        postgresql_where=sa.text("role = 'forward' AND left_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("call_legs_live_forward_idx", table_name="call_legs")
