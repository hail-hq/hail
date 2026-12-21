"""A saved AI line records whether it says the call is recorded:
``ai_disclosure_line_tells_recording`` on ``agents`` and
``organization_call_settings``.

Hail's text model reads a custom AI line when it is saved
(``hailhq.core.ai_line_check``). Its answer also says whether the line tells
the person the call is recorded; the voicebot then skips its own recording
notice after that line. Existing rows start NULL (never checked): their
calls keep the notice (the safe side), and the next save of the row reads
the line once to learn it, even when the line itself did not change.

Tables checked: the flag describes one saved line, so it sits next to that
line's column on the two tables that hold one, ``agents.ai_disclosure_line``
and ``organization_call_settings.ai_disclosure_line``. No other table holds
an AI line, and a state table for one boolean per line would split the line
from its own check result.

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0112"
down_revision: str | None = "0111"
branch_labels = None
depends_on = None

_TABLES = ("agents", "organization_call_settings")
_COLUMN = "ai_disclosure_line_tells_recording"


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column(_COLUMN, sa.Boolean(), nullable=True),
        )


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, _COLUMN)
