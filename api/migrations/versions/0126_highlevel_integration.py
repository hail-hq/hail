"""Integration connections may be a GoHighLevel account: ``highlevel`` joins
``integration_connections_provider_check``.

An agency's sign-in covers many business accounts, so the connection also
says which one the agents work in: ``integration_connections.account_id``,
the tool's own id for it. NULL: none picked yet, or a tool whose sign-in is
one account.

No new table: the sign-in is the same kind of record as the other connected
tools (Nango's ids and the account name), and one connection works in one
account.

Revision ID: 0126
Revises: 0125
Create Date: 2026-12-28 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0126"
down_revision: str | None = "0125"
branch_labels = None
depends_on = None

_NAME = "integration_connections_provider_check"
_ACCOUNT = "integration_connections_account_id_check"
_BEFORE = "provider IN ('zendesk', 'google_calendar', 'outlook_calendar')"


def upgrade() -> None:
    op.drop_constraint(_NAME, "integration_connections", type_="check")
    op.create_check_constraint(
        _NAME,
        "integration_connections",
        "provider IN ('zendesk', 'google_calendar', 'outlook_calendar', 'highlevel')",
    )
    op.add_column("integration_connections", sa.Column("account_id", sa.Text()))
    op.create_check_constraint(_ACCOUNT, "integration_connections", "account_id <> ''")


def downgrade() -> None:
    op.drop_constraint(_ACCOUNT, "integration_connections", type_="check")
    op.drop_column("integration_connections", "account_id")
    # Such a connection cannot stay under the old rule: its row goes (the
    # Nango sign-in stays until deleted in Nango).
    op.execute("DELETE FROM integration_connections WHERE provider = 'highlevel'")
    op.drop_constraint(_NAME, "integration_connections", type_="check")
    op.create_check_constraint(_NAME, "integration_connections", _BEFORE)
