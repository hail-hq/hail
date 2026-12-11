"""Top-up reminder state on ``number_offers``.

A buyer who clicks Buy without enough credits gets a 402. The quote now keeps
that moment (``short_of_funds_at``). An hour later, if the organization has
bought no number since, the API asks hail.so to email one reminder and stamps
``reminded_at``. A reminded quote is kept 7 days, so one organization gets at
most one reminder a week.

Tables checked first: ``number_offers`` holds the quote the buyer tried to
pay for, and both facts are about that one try. ``number_dunning`` is the
warn-then-release state of numbers already owned, so it does not fit. Existing
rows keep NULL.

Revision ID: 0100
Revises: 0099
"""

from __future__ import annotations

from alembic import op

revision: str = "0100"
down_revision: str | None = "0099"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE number_offers
          ADD COLUMN short_of_funds_at TIMESTAMPTZ,
          ADD COLUMN reminded_at TIMESTAMPTZ
    """)
    # The reminder pass reads only quotes still waiting for one.
    op.execute("""
        CREATE INDEX ix_number_offers_awaiting_reminder
          ON number_offers (short_of_funds_at)
          WHERE short_of_funds_at IS NOT NULL AND reminded_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_number_offers_awaiting_reminder")
    op.execute("""
        ALTER TABLE number_offers
          DROP COLUMN reminded_at,
          DROP COLUMN short_of_funds_at
    """)
