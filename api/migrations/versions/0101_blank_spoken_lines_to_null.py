"""Greetings and AI lines saved as only spaces become NULL.

The API now treats an empty or whitespace-only ``first_message`` or
``ai_disclosure_line`` as not set (``hailhq.core.schemas.blank_to_none``).
Rows saved before that rule can still hold one. A blank agent AI line also
hid the workspace line, because the call settings resolve the agent's line
first. This sets those values to NULL so stored rows match the API rule.

Data only: no table or column changes. Columns: ``agents.first_message``,
``agents.ai_disclosure_line`` and ``organization_call_settings.ai_disclosure_line``.
Idempotent. The downgrade does nothing: the spaces carried no meaning.

Revision ID: 0101
Revises: 0100
"""

from __future__ import annotations

from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE agents SET first_message = NULL
         WHERE first_message ~ '^\\s*$'
    """)
    op.execute("""
        UPDATE agents SET ai_disclosure_line = NULL
         WHERE ai_disclosure_line ~ '^\\s*$'
    """)
    op.execute("""
        UPDATE organization_call_settings SET ai_disclosure_line = NULL
         WHERE ai_disclosure_line ~ '^\\s*$'
    """)


def downgrade() -> None:
    pass
