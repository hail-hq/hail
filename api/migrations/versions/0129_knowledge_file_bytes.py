"""A knowledge file may be up to 100 MB: ``organization_knowledge_file_bytes_check``
and the default of ``organization_knowledge.max_file_bytes``.

The old ceiling, 25 MB, came from upload bodies read into memory. Files the
console sends go straight to storage, and printed manuals with photos are
often larger. Rows still at the old default get the new one; a row with its
own limit keeps it.

Revision ID: 0129
Revises: 0128
Create Date: 2026-12-30 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0129"
down_revision: str | None = "0128"
branch_labels = None
depends_on = None

_TABLE = "organization_knowledge"
_NAME = "organization_knowledge_file_bytes_check"
_OLD_DEFAULT = 20 * 1024 * 1024
_OLD_MAX = 25 * 1024 * 1024
_NEW = 100 * 1024 * 1024


def upgrade() -> None:
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(_NAME, _TABLE, f"max_file_bytes BETWEEN 1 AND {_NEW}")
    op.alter_column(_TABLE, "max_file_bytes", server_default=str(_NEW))
    op.execute(
        f"UPDATE {_TABLE} SET max_file_bytes = {_NEW}, updated_at = now() "
        f"WHERE max_file_bytes = {_OLD_DEFAULT}"
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE {_TABLE} SET max_file_bytes = {_OLD_DEFAULT}, updated_at = now() "
        f"WHERE max_file_bytes > {_OLD_MAX}"
    )
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(
        _NAME, _TABLE, f"max_file_bytes BETWEEN 1 AND {_OLD_MAX}"
    )
    op.alter_column(_TABLE, "max_file_bytes", server_default=str(_OLD_DEFAULT))
