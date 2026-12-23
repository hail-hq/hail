"""Free code sends: one row per phone check code Hail paid for.

The caps on free codes (per workspace and per user for good, per phone per
day, across every workspace per hour and day) count these rows under one
lock. Tables checked:

* ``phone_checks``: one row per workspace and phone, its ``send_log``
  keeps one day, and the row goes with its workspace (retention, account
  deletion, data requests), so a count kept there resets.
* ``agent_send_log`` (the counter behind other caps): no user column, and
  account deletion clears it per workspace.
* ``usage_events``: billing units the rater prices; free codes are not
  billed.

None of them outlives the workspace and names the person who asked, so
this is a new table, with no FK, kept when a workspace goes.

Revision ID: 0114
Revises: 0113
Create Date: 2026-12-23 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0114"
down_revision: str | None = "0113"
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
            "kind IN ('welcome','trial')", name="free_code_sends_kind_check"
        ),
    )
    op.create_index("free_code_sends_org_idx", "free_code_sends", ["organization_id"])
    op.create_index("free_code_sends_user_idx", "free_code_sends", ["user_id"])
    op.create_index(
        "free_code_sends_phone_idx", "free_code_sends", ["phone_e164", "sent_at"]
    )
    op.create_index(
        "free_code_sends_kind_sent_idx", "free_code_sends", ["kind", "sent_at"]
    )


def downgrade() -> None:
    op.drop_table("free_code_sends")
