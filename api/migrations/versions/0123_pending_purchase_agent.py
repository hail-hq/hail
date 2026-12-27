"""A number Hail buys on approval is answered by the agent the workspace named.

``number_offers`` gains ``buy_connect_agent_id``: the agent a purchase that
waits for an approval puts on its number once it is bought. It is emptied
once the agent is on the number, or when there is nothing left to connect,
so an agent taken off that number later never comes back. ``buy_names_agent``
stays true: the onboarding setup never goes on the number of such a purchase.

Tables checked: ``number_offers`` holds the rest of that purchase already, so
it is extended. ``onboarding_setups`` holds one setup per workspace, not one
per purchase. ``phone_numbers`` has no row for the number until it is
ordered, and keeps no state of a job.

Revision ID: 0123
Revises: 0122
Create Date: 2026-12-27 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0123"
down_revision: str | None = "0122"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "number_offers",
        sa.Column(
            "buy_names_agent",
            sa.Boolean(),
            server_default=sa.text("FALSE"),
            nullable=False,
        ),
    )
    op.add_column(
        "number_offers",
        sa.Column(
            "buy_connect_agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agents.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "number_offers_buy_connect_agent_check",
        "number_offers",
        "(buy_connect_agent_id IS NULL OR buy_names_agent)"
        " AND (NOT buy_names_agent OR buy_when_approved_at IS NOT NULL)",
    )
    op.create_index(
        "ix_number_offers_buy_connect_agent",
        "number_offers",
        ["buy_connect_agent_id"],
        postgresql_where=sa.text("buy_connect_agent_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_number_offers_buy_connect_agent", table_name="number_offers")
    op.drop_constraint(
        "number_offers_buy_connect_agent_check", "number_offers", "check"
    )
    op.drop_column("number_offers", "buy_connect_agent_id")
    op.drop_column("number_offers", "buy_names_agent")
