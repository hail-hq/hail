"""Free code sends: one row per phone check code Hail sent.

Every code is free. The rate limits on codes (per phone, per workspace and
per person, per hour and per day, and across every workspace with no number
of its own) count these rows under one lock. Tables checked:

* ``phone_checks``: one row per workspace and phone, and the row goes with
  its workspace (retention, account deletion, data requests), so a count
  per person or per phone kept there resets.
* ``agent_send_log`` (the counter behind other caps): no user column, and
  account deletion clears it per workspace.
* ``usage_events``: billing units the rater prices; codes are not billed.

None of them outlives the workspace and names the person who asked, so
this is a new table, with no FK. Rows past the longest window are dropped.

Revision ID: 0115
Revises: 0114
Create Date: 2026-12-23 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0115"
down_revision: str | None = "0114"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "free_code_sends",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("phone_e164", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('trial','number')", name="free_code_sends_kind_check"
        ),
    )
    op.create_index(
        "free_code_sends_org_idx", "free_code_sends", ["organization_id", "sent_at"]
    )
    op.create_index(
        "free_code_sends_user_idx", "free_code_sends", ["user_id", "sent_at"]
    )
    op.create_index(
        "free_code_sends_phone_idx", "free_code_sends", ["phone_e164", "sent_at"]
    )
    op.create_index(
        "free_code_sends_kind_sent_idx", "free_code_sends", ["kind", "sent_at"]
    )
    op.create_index("free_code_sends_sent_idx", "free_code_sends", ["sent_at"])


def downgrade() -> None:
    op.drop_table("free_code_sends")
