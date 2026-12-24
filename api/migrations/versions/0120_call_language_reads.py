"""The languages an agent setup allows, read once: ``call_language_reads``.

A call whose instructions allow more than one language asks Hail's house
model which ones, from the instructions and the first line. The answer is
the same for every call with the same setup, so the voicebot keeps it here
by a hash of the setup and the next call reads it at the start, with no
wait before the greeting. A row holds no text of the setup: the hash, the
language codes and the opening's language.

Tables checked:
* ``agents``: a call can carry its own instructions (``POST /v1/calls``
  with ``system_prompt``), with no agent row, and an agent's own
  instructions change when it is saved: a column there misses the first
  and goes stale on the second.
* ``calls``: one row per call, and the answer is shared across calls.
* ``agent_send_log``: counts sends for caps; this is no send.
None of them holds a fact about a setup shared by many calls, so this is a
new table, keyed by workspace and hash, with a bare ``organization_id``
like the other tables of a workspace (hail-website owns ``organizations``).
A row unused for a month is deleted as new reads are stored, found by the
``read_at`` index, so setups used once (one prompt per lead) never pile up.

Revision ID: 0120
Revises: 0116
Create Date: 2026-12-24 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0120"
down_revision: str | None = "0116"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "call_language_reads",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("setup_sha256", sa.Text(), nullable=False),
        sa.Column("languages", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("opening", sa.Text(), nullable=True),
        sa.Column(
            "read_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("organization_id", "setup_sha256"),
        sa.CheckConstraint(
            "char_length(setup_sha256) = 64",
            name="call_language_reads_sha256_len",
        ),
    )
    op.create_index(
        "call_language_reads_read_at_idx", "call_language_reads", ["read_at"]
    )


def downgrade() -> None:
    op.drop_table("call_language_reads")
