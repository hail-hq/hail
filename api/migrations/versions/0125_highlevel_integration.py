"""Integration connections may be a GoHighLevel account: ``highlevel`` joins
``integration_connections_provider_check``.

No new table: the sign-in is the same kind of record as the other connected
tools (Nango's ids and the account name).

Revision ID: 0125
Revises: 0124
Create Date: 2026-12-28 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0125"
down_revision: str | None = "0124"
branch_labels = None
depends_on = None

_NAME = "integration_connections_provider_check"
_BEFORE = "provider IN ('zendesk', 'google_calendar', 'outlook_calendar')"


def upgrade() -> None:
    op.drop_constraint(_NAME, "integration_connections", type_="check")
    op.create_check_constraint(
        _NAME,
        "integration_connections",
        "provider IN ('zendesk', 'google_calendar', 'outlook_calendar', 'highlevel')",
    )


def downgrade() -> None:
    # Such a connection cannot stay under the old rule: its row goes (the
    # Nango sign-in stays until deleted in Nango).
    op.execute("DELETE FROM integration_connections WHERE provider = 'highlevel'")
    op.drop_constraint(_NAME, "integration_connections", type_="check")
    op.create_check_constraint(_NAME, "integration_connections", _BEFORE)
