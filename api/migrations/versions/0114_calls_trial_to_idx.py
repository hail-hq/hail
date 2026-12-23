"""Index calls by destination for free trial calls.

Counts the trial calls to one phone across every workspace
(``trial_call_refusal`` in hailhq.core.call_trial): rows whose metadata has
the ``call_trial`` key. A workspace's own count uses the indexes that start
with ``organization_id``.

Built CONCURRENTLY so calls keep writing while it builds. That cannot run in
a transaction, hence the autocommit block.

Revision ID: 0114
Revises: 0113
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision: str = "0114"
down_revision: str | None = "0113"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "calls_trial_to_idx",
            "calls",
            ["to_e164"],
            postgresql_where=text("metadata ? 'call_trial'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "calls_trial_to_idx",
            table_name="calls",
            postgresql_concurrently=True,
        )
