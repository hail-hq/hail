"""Add welcome_calls: Hail's one signup welcome call per user and per phone.

A new user who gives a phone number at signup gets one call from Hail's AI
voice agent (``hailhq.core.welcome_calls``). The row holds the job state:
when to dial, how many dials, the last call, the opt-out and the summary
email to Hail's team. Its unique keys are the rule "one welcome call per
user and one per phone, ever".

Tables checked first:
- ``calls``: the call itself is a ``calls`` row as usual. Retry counts, due
  times and summary state are job state, and entity tables stay lean.
- ``phone_checks``: proof a workspace can answer a phone, per workspace and
  phone. A welcome call is per user and per phone across every workspace,
  and holds no code.
- ``sms_trial_phones``: one phone per workspace for trial texts, with
  texting consent fields. Different record and different key.
- ``number_dunning``: reminder state for numbers. Keyed by number, not by
  user or phone.
- ``users`` (website-owned, read-only here) and ``organizations``: entity
  tables; no job state on them.
None fits, so a new table.

Downgrade drops the table: welcome call history is lost and a user could be
called again.

Revision ID: 0109
Revises: 0108
"""

from __future__ import annotations

from alembic import op

revision: str = "0109"
down_revision: str | None = "0108"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
        CREATE TABLE welcome_calls (
          id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          user_id            UUID NOT NULL,
          organization_id    UUID NOT NULL,
          phone_e164         TEXT NOT NULL,
          first_name         TEXT NOT NULL,
          workspace_name     TEXT NOT NULL,
          email              TEXT NOT NULL,
          status             TEXT NOT NULL DEFAULT 'scheduled',
          due_at             TIMESTAMPTZ NOT NULL,
          attempts           SMALLINT NOT NULL DEFAULT 0,
          last_call_id       UUID,
          opted_out_at       TIMESTAMPTZ,
          summary_claimed_at TIMESTAMPTZ,
          summary_sent_at    TIMESTAMPTZ,
          created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
          updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
          CONSTRAINT welcome_calls_user_id_key UNIQUE (user_id),
          CONSTRAINT welcome_calls_phone_e164_key UNIQUE (phone_e164),
          CONSTRAINT welcome_calls_last_call_id_fkey
            FOREIGN KEY (last_call_id) REFERENCES calls(id) ON DELETE SET NULL,
          CONSTRAINT welcome_calls_status_check CHECK (
            status IN ('scheduled','calling','answered','unanswered','refused')
          ),
          CONSTRAINT welcome_calls_attempts_check CHECK (attempts BETWEEN 0 AND 2),
          CONSTRAINT welcome_calls_e164_check
            CHECK (phone_e164 ~ '^\+[1-9][0-9]{6,14}$')
        )
        """)
    op.execute("""
        CREATE INDEX welcome_calls_due_idx ON welcome_calls (due_at)
         WHERE status = 'scheduled'
        """)
    op.execute(
        "CREATE INDEX welcome_calls_last_call_id_idx ON welcome_calls (last_call_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS welcome_calls")
