"""Calls at the same time: a per-workspace limit on live phone calls.

* ``organization_plans.concurrent_calls``: the most live phone calls the
  workspace can have at once, set by staff on a contract (Enterprise).
  NULL: the tier's default (hailhq.core.plans.CONCURRENT_CALLS). The billing
  site never writes it, so a plan sync leaves it alone.
* ``too_many_calls`` in the ``call_end_reason`` ENUM: an inbound call Hail
  refused because the workspace already had its limit of live calls.
* ``too_many_calls_from_caller``: the same, because the caller already had
  its limit of live calls (hailhq.core.plans.CALLS_PER_CALLER).

``ALTER TYPE ... ADD VALUE`` cannot run inside a transaction, hence the
autocommit block (same shape as 0046).

Revision ID: 0096
Revises: 0095
"""

from __future__ import annotations

from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE organization_plans
          ADD COLUMN concurrent_calls INTEGER
            CONSTRAINT organization_plans_concurrent_calls_check
            CHECK (concurrent_calls > 0)
    """)
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE call_end_reason ADD VALUE IF NOT EXISTS 'too_many_calls'"
        )
        op.execute(
            "ALTER TYPE call_end_reason "
            "ADD VALUE IF NOT EXISTS 'too_many_calls_from_caller'"
        )


def downgrade() -> None:
    op.execute("ALTER TABLE organization_plans DROP COLUMN concurrent_calls")
    # Postgres cannot drop a single ENUM value; leaving it is harmless.
