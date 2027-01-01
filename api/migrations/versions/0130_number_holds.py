"""``number_holds``: the number a workspace keeps in its cart.

One row per workspace: the number, until when Hail keeps it from every other
workspace (``expires_at``), and the carrier's own reservation where it makes
one (``reservation_id``, ``reserved_until``). The row stays after the hold
ended, so a page can say the number went back on sale.

Tables checked: ``number_offers`` holds quotes, many per workspace and per
number, each with its own price and expiry, deleted a day after they expire;
a hold belongs to the workspace and the number, and the purchase uses a
newer quote than the pick did. ``phone_numbers`` holds numbers that are
bought or ordered. ``onboarding_setups`` is one row per workspace, but it is
the website's record of onboarding, and a hold is asked for from any client.
None holds a number kept for a short time, so it gets a table.

Revision ID: 0130
Revises: 0129
Create Date: 2027-01-01 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0130"
down_revision: str | None = "0129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "number_holds",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("e164", sa.Text(), nullable=False),
        sa.Column("country_code", sa.Text(), nullable=False),
        sa.Column("number_type", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reservation_id", sa.Text(), nullable=True),
        sa.Column("reserved_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(reservation_id IS NULL) = (reserved_until IS NULL)",
            name="number_holds_reservation_check",
        ),
    )
    op.create_index("ix_number_holds_e164", "number_holds", ["e164"])


def downgrade() -> None:
    op.drop_table("number_holds")
