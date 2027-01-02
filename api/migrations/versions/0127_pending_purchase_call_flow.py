"""A number Hail buys on approval gets the call flow the workspace picked.

``number_offers`` gains ``buy_call_flow``, the call flow (a ``FlowIn`` body) a
purchase that waits for an approval puts on its number once it is bought. It
is kept while ``buy_agent_owes`` lists calls: with it, the agent the purchase
names is owed texts only.

Tables checked: ``number_offers`` holds the rest of that purchase already,
also the agent it names, so it is extended. ``call_flows`` and its steps
belong to a number, which has no row until it is ordered.
``onboarding_setups`` holds one setup per workspace, not one per purchase.

Revision ID: 0127
Revises: 0126
Create Date: 2026-12-29 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0127"
down_revision: str | None = "0126"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "number_offers",
        sa.Column("buy_call_flow", postgresql.JSONB(), nullable=True),
    )
    op.create_check_constraint(
        "number_offers_buy_call_flow_check",
        "number_offers",
        "buy_call_flow IS NULL OR (jsonb_typeof(buy_call_flow) = 'object'"
        " AND COALESCE('voice' = ANY (buy_agent_owes), FALSE))",
    )
    op.create_index(
        "ix_number_offers_buy_call_flow",
        "number_offers",
        ["number_id"],
        postgresql_where=sa.text("buy_call_flow IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_number_offers_buy_call_flow", table_name="number_offers")
    op.drop_constraint("number_offers_buy_call_flow_check", "number_offers", "check")
    op.drop_column("number_offers", "buy_call_flow")
