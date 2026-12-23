"""Every code send of a phone check, counted for good: ``sends_total`` on
``phone_checks``.

``send_log`` keeps only the last day of sends (the per-day limits read it),
so it cannot hold a total for ever. The free codes a workspace gets to prove
its phone for free trial calls count every send it ever made: ``issue_code``
adds one under the workspace lock, ``undo_code`` takes it back for a send
that never went out. Existing rows start from the sends their log still
holds.

Tables checked: ``audit_logs`` is written outside the send's transaction
and not for every send; ``organizations`` is a lean entity table. The
count is a fact about each phone check row, summed per workspace, so it
extends ``phone_checks`` (no new table).

Revision ID: 0113
Revises: 0112
Create Date: 2026-12-23 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0113"
down_revision: str | None = "0112"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "phone_checks",
        sa.Column(
            "sends_total", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.execute("UPDATE phone_checks SET sends_total = jsonb_array_length(send_log)")
    op.create_check_constraint(
        "phone_checks_sends_total_nonneg", "phone_checks", "sends_total >= 0"
    )


def downgrade() -> None:
    op.drop_constraint("phone_checks_sends_total_nonneg", "phone_checks")
    op.drop_column("phone_checks", "sends_total")
