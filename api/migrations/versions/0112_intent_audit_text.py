"""Remove the model's sentences from the send intent check's audit entries.

The send intent check (``hailhq.core.compliance_gate``) keeps facts with
fixed values in ``audit_log.payload``, never text the model wrote about a
call or a text: that text can repeat details of the person contacted, and
the audit log outlives the content. This removes the two text fields,
``reason`` and ``recipient_country_rules_note``, from the check's part of
entries that have them (under ``compliance`` for a send, ``checks`` for a
refusal). The facts, the refusal and the entry's own ``reason`` stay.

Data only: no table or column changes. Idempotent. The downgrade does
nothing: the removed text is not kept anywhere.

Revision ID: 0112
Revises: 0111
"""

from __future__ import annotations

from alembic import op

revision: str = "0112"
down_revision: str | None = "0111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for part in ("compliance", "checks"):
        reason = f"'{{{part},intent,reason}}'"
        note = f"'{{{part},intent,recipient_country_rules_note}}'"
        op.execute(
            f"UPDATE audit_log SET payload = payload #- {reason} #- {note} "
            f"WHERE payload #> {reason} IS NOT NULL "
            f"OR payload #> {note} IS NOT NULL"
        )


def downgrade() -> None:
    pass
