"""An HTTP tool says how it calls the customer's API: ``method`` and
``body_mode`` on ``agent_http_tools``.

Both describe one saved tool, so they extend its table (no new one). The
server defaults are what every saved tool does today: a POST with Hail's
envelope. GET has no body, so it never goes with the envelope.

Revision ID: 0110
Revises: 0109
Create Date: 2026-12-16 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0110"
down_revision: str | None = "0109"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_http_tools",
        sa.Column(
            "method", sa.Text(), server_default=sa.text("'POST'"), nullable=False
        ),
    )
    op.add_column(
        "agent_http_tools",
        sa.Column(
            "body_mode",
            sa.Text(),
            server_default=sa.text("'envelope'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "agent_http_tools_method_check",
        "agent_http_tools",
        "method IN ('GET', 'POST', 'PUT', 'PATCH')",
    )
    op.create_check_constraint(
        "agent_http_tools_body_mode_check",
        "agent_http_tools",
        "body_mode = 'arguments' OR (body_mode = 'envelope' AND method <> 'GET')",
    )


def downgrade() -> None:
    op.drop_constraint("agent_http_tools_body_mode_check", "agent_http_tools")
    op.drop_constraint("agent_http_tools_method_check", "agent_http_tools")
    op.drop_column("agent_http_tools", "body_mode")
    op.drop_column("agent_http_tools", "method")
