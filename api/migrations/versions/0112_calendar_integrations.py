"""Integration connections may be calendars: ``google_calendar`` and
``outlook_calendar`` join ``zendesk`` in
``integration_connections_provider_check``.

No new table: a calendar sign-in is the same kind of record as a Zendesk
one (Nango's ids and the account name).

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0112"
down_revision: str | None = "0111"
branch_labels = None
depends_on = None

_NAME = "integration_connections_provider_check"


def upgrade() -> None:
    op.drop_constraint(_NAME, "integration_connections", type_="check")
    op.create_check_constraint(
        _NAME,
        "integration_connections",
        "provider IN ('zendesk', 'google_calendar', 'outlook_calendar')",
    )


def downgrade() -> None:
    # A calendar connection cannot stay under the old rule: its row goes
    # (the Nango sign-in stays until deleted in Nango).
    op.execute("DELETE FROM integration_connections WHERE provider <> 'zendesk'")
    op.drop_constraint(_NAME, "integration_connections", type_="check")
    op.create_check_constraint(
        _NAME, "integration_connections", "provider IN ('zendesk')"
    )
