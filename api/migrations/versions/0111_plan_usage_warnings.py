"""A plan month records which usage warning its owners got:
``warned_minutes_pct``, ``warned_texts_pct`` and ``warned_emails_pct`` on
``plan_allowances``.

The billing site emails a workspace's owners once when a plan month has used
80% of its minutes, texts or emails, and once more at 100%. Each column holds
the last warning sent for that use in that month: 0 (none), 80 or 100. A new
month starts at 0. A plan change inside the month keeps a warning only while
it is still true of the new included amount, so an upgrade warns again. A
month carried into a new billing date carries its warnings with its usage.

Tables checked: ``number_dunning`` holds warnings about numbers (low balance,
idle), one row per workspace and reason, not per plan month and use.
``plan_allowances`` already holds one row per workspace per plan month with
the used and included amounts the warning reads, so the warning state
extends it (no new table).

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-21 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0111"
down_revision: str | None = "0110"
branch_labels = None
depends_on = None

_USES = ("minutes", "texts", "emails")


def upgrade() -> None:
    for use in _USES:
        op.add_column(
            "plan_allowances",
            sa.Column(
                f"warned_{use}_pct",
                sa.SmallInteger(),
                server_default=sa.text("0"),
                nullable=False,
            ),
        )
        op.create_check_constraint(
            f"plan_allowances_warned_{use}_pct_check",
            "plan_allowances",
            f"warned_{use}_pct IN (0, 80, 100)",
        )


def downgrade() -> None:
    for use in _USES:
        op.drop_constraint(
            f"plan_allowances_warned_{use}_pct_check", "plan_allowances", "check"
        )
        op.drop_column("plan_allowances", f"warned_{use}_pct")
