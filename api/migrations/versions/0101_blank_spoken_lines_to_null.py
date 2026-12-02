"""Greetings and AI lines saved as only spaces become NULL.

The API now treats an empty or whitespace-only ``first_message`` or
``ai_disclosure_line`` as not set (``hailhq.core.schemas.blank_to_none``).
Rows saved before that rule can still hold one. A blank agent AI line also
hid the workspace line, because the call settings resolve the agent's line
first. This sets those values to NULL so stored rows match the API rule.

"Blank" is Python's ``str.strip()`` rule, Unicode spaces included (a
no-break space, for example), not the database locale's.

Data only: no table or column changes. Columns: ``agents.first_message``,
``agents.ai_disclosure_line`` and ``organization_call_settings.ai_disclosure_line``.
Idempotent. The downgrade does nothing: the spaces carried no meaning.

Revision ID: 0101
Revises: 0100
"""

from __future__ import annotations

import sys

import sqlalchemy as sa
from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels = None
depends_on = None

COLUMNS = (
    ("agents", "first_message"),
    ("agents", "ai_disclosure_line"),
    ("organization_call_settings", "ai_disclosure_line"),
)


def upgrade() -> None:
    # Every character str.strip() removes. NUL is left out: Postgres text
    # cannot hold it.
    spaces = "".join(c for c in map(chr, range(1, sys.maxunicode + 1)) if c.isspace())
    for table, column in COLUMNS:
        op.execute(
            sa.text(
                f"UPDATE {table} SET {column} = NULL "
                f"WHERE btrim({column}, :spaces) = ''"
            ).bindparams(spaces=spaces)
        )


def downgrade() -> None:
    pass
