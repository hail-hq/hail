"""Why a plan ended: ``organization_plans.end_reason``.

The billing site writes Stripe's ``cancellation_details.reason`` with
``ended_at``. A plan Stripe cancels after every card retry failed
(``payment_failed``) keeps the workspace's knowledge files for 30 days, so a
customer who pays gets them back; a customer's own cancel deletes them at
the end, as the cancel notices say (hailhq.core.knowledge.access).

Tables checked first: ``organization_plans`` already holds one row per
subscription with its status and end; the reason is one more fact about
that end, so it is a column there, not a new table. Existing rows keep NULL
(no plan has ended with knowledge files yet).

Revision ID: 0098
Revises: 0097
"""

from __future__ import annotations

from alembic import op

revision: str = "0098"
down_revision: str | None = "0097"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE organization_plans
          ADD COLUMN end_reason TEXT,
          ADD CONSTRAINT organization_plans_end_reason_check CHECK (
            end_reason IS NULL OR end_reason IN (
              'cancellation_requested', 'payment_failed', 'payment_disputed',
              'canceled_by_retention_policy'
            )
          )
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE organization_plans
          DROP CONSTRAINT organization_plans_end_reason_check,
          DROP COLUMN end_reason
    """)
