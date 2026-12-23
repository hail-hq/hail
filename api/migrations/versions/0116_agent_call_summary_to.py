"""An agent emails a summary of each call to the people it names:
``agents.call_summary_to``.

Each entry is a contact wire id (``hailhq.core.contact_ids``): a saved
contact's id, or ``member:<user id>`` for a workspace member. After a call
the agent took, the call summary worker writes a short summary and Hail
emails it to each of them from the workspace's sender.

Tables checked: ``agent_handover_contacts`` holds the people an agent may
hand a live call to. Its rows need a phone and a note that tells the agent
when to hand over, and every handover query reads all its rows as people to
dial; summary recipients need an email address, no note, and are never
dialed, so a ``kind`` column there would make every handover query filter it.
An email recipient is a setting of the agent, like ``agents.integration_tools``,
so it is a column on ``agents``. Who is a member is checked when the email
is sent, so a person who left the workspace gets nothing.

``agents.call_summary_since`` is when the list was last turned on (went
from empty to not empty): a call that
ended before it gets no email, so turning the emails on never sends them
for older calls. ``updated_at`` cannot say this: every edit of the agent
moves it, and would drop the email of a call that just ended.

Revision ID: 0116
Revises: 0115
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

from alembic import op

revision: str = "0116"
down_revision: str | None = "0115"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agents ADD COLUMN call_summary_to TEXT[] NOT NULL DEFAULT '{}'"
    )
    op.execute("ALTER TABLE agents ADD COLUMN call_summary_since TIMESTAMPTZ")
    op.execute(
        "ALTER TABLE agents ADD CONSTRAINT agents_call_summary_to_len "
        "CHECK (cardinality(call_summary_to) <= 10)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN call_summary_since")
    op.execute("ALTER TABLE agents DROP COLUMN call_summary_to")
