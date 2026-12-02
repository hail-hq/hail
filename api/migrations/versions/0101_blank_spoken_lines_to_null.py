"""Greetings and AI lines saved as only spaces become NULL.

The API now treats an empty or whitespace-only ``first_message`` or
``ai_disclosure_line`` as not set (``hailhq.core.schemas.blank_to_none``).
Rows saved before that rule can still hold one. A blank agent AI line also
hid the workspace line, because the call settings resolve the agent's line
first. This sets those values to NULL so stored rows match the API rule.

"Blank" is Python's ``str.strip()`` rule, Unicode spaces included (a
no-break space, for example), not the database locale's. Like the rest of
Hail, it expects a UTF8 database.

Data only: no table or column changes. Columns: ``agents.first_message``,
``agents.ai_disclosure_line`` and ``organization_call_settings.ai_disclosure_line``.
Idempotent. The downgrade does nothing: the spaces carried no meaning.

Revision ID: 0101
Revises: 0100
"""

from __future__ import annotations

import sys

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
    # Every character str.strip() removes, written as chr() codes so the SQL
    # stays printable (the deploy log prints it). NUL is left out: Postgres
    # text cannot hold it.
    codes = [n for n in range(1, sys.maxunicode + 1) if chr(n).isspace()]
    spaces = " || ".join(f"chr({n})" for n in codes)
    for table, column in COLUMNS:
        op.execute(
            f"UPDATE {table} SET {column} = NULL "
            f"WHERE btrim({column}, {spaces}) = ''"
        )


def downgrade() -> None:
    pass
