"""Add sample runs to welcome_calls: the free sample of a new user's setup.

Before they pay, Hail sends a new user a sample of their own setup: their
agent calls them, a passed call, a sample caller, a sample text and a sample
email (``hailhq.core.welcome_calls``). It is the same job as the welcome
call (one run per person and per phone, Hail's pool line, Hail pays, the
same worker), so it is a second ``kind`` of ``welcome_calls`` row, not a new
table. Tables checked first: ``calls`` (each call of a run is still a calls
row; steps and the text and email state are job state), ``phone_checks``
and ``sms_trial_phones`` (proof of a phone, no job), ``number_dunning``
(reminders keyed by number).

The unique keys become partial, one set per kind: a person who had the
welcome call can still get a sample. A sample is also one per workspace.

Downgrade drops the sample rows with the new columns and restores the
welcome call's plain unique keys.

Revision ID: 0123
Revises: 0122
"""

from __future__ import annotations

from alembic import op

revision: str = "0123"
down_revision: str | None = "0122"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE welcome_calls
          ADD COLUMN kind TEXT NOT NULL DEFAULT 'welcome',
          ADD COLUMN agent_id UUID,
          ADD COLUMN steps TEXT[] NOT NULL DEFAULT '{}',
          ADD COLUMN step SMALLINT NOT NULL DEFAULT 0,
          ADD COLUMN text_status TEXT,
          ADD COLUMN email_status TEXT,
          ADD COLUMN text_sent_at TIMESTAMPTZ,
          ADD COLUMN text_segments SMALLINT NOT NULL DEFAULT 0,
          ADD COLUMN email_sent_at TIMESTAMPTZ,
          ADD COLUMN restarts SMALLINT NOT NULL DEFAULT 0,
          ADD COLUMN step_started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          ADD COLUMN text_consent_version TEXT,
          ADD COLUMN text_consent_at TIMESTAMPTZ,
          ADD CONSTRAINT welcome_calls_agent_id_fkey
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE SET NULL,
          ADD CONSTRAINT welcome_calls_kind_check
            CHECK (kind IN ('welcome','sample')),
          ADD CONSTRAINT welcome_calls_steps_check
            CHECK (steps <@ ARRAY['agent','passed','caller']::text[]
                   AND cardinality(steps) <= 2),
          ADD CONSTRAINT welcome_calls_step_check CHECK (step BETWEEN 0 AND 1),
          ADD CONSTRAINT welcome_calls_text_status_check
            CHECK (text_status IN ('scheduled','sending','sent','skipped','failed')),
          ADD CONSTRAINT welcome_calls_email_status_check
            CHECK (email_status IN ('scheduled','sending','sent','skipped','failed')),
          ADD CONSTRAINT welcome_calls_restarts_check
            CHECK (restarts BETWEEN 0 AND 1),
          ADD CONSTRAINT welcome_calls_welcome_shape_check
            CHECK (kind = 'sample' OR (cardinality(steps) = 0
                   AND agent_id IS NULL AND text_status IS NULL
                   AND email_status IS NULL AND restarts = 0
                   AND text_consent_version IS NULL)),
          ADD CONSTRAINT welcome_calls_text_consent_check
            CHECK ((text_consent_version IS NULL) = (text_consent_at IS NULL))
        """)
    op.execute("ALTER TABLE welcome_calls DROP CONSTRAINT welcome_calls_user_id_key")
    op.execute("ALTER TABLE welcome_calls DROP CONSTRAINT welcome_calls_phone_e164_key")
    op.execute("""
        CREATE UNIQUE INDEX welcome_calls_user_id_key ON welcome_calls (user_id)
         WHERE kind = 'welcome'
        """)
    op.execute("""
        CREATE UNIQUE INDEX welcome_calls_phone_e164_key
            ON welcome_calls (phone_e164) WHERE kind = 'welcome'
        """)
    op.execute("""
        CREATE UNIQUE INDEX welcome_calls_sample_user_key ON welcome_calls (user_id)
         WHERE kind = 'sample'
        """)
    op.execute("""
        CREATE UNIQUE INDEX welcome_calls_sample_phone_key
            ON welcome_calls (phone_e164) WHERE kind = 'sample'
        """)
    op.execute("""
        CREATE UNIQUE INDEX welcome_calls_sample_org_key
            ON welcome_calls (organization_id) WHERE kind = 'sample'
        """)
    op.execute("CREATE INDEX welcome_calls_agent_id_idx ON welcome_calls (agent_id)")
    # Rows made before: their one step started when they were asked for.
    op.execute("UPDATE welcome_calls SET step_started_at = created_at")


def downgrade() -> None:
    op.execute("DELETE FROM welcome_calls WHERE kind = 'sample'")
    for name in (
        "welcome_calls_agent_id_idx",
        "welcome_calls_sample_org_key",
        "welcome_calls_sample_phone_key",
        "welcome_calls_sample_user_key",
        "welcome_calls_phone_e164_key",
        "welcome_calls_user_id_key",
    ):
        op.execute(f"DROP INDEX IF EXISTS {name}")
    op.execute("""
        ALTER TABLE welcome_calls
          ADD CONSTRAINT welcome_calls_user_id_key UNIQUE (user_id),
          ADD CONSTRAINT welcome_calls_phone_e164_key UNIQUE (phone_e164),
          DROP COLUMN text_consent_at,
          DROP COLUMN text_consent_version,
          DROP COLUMN step_started_at,
          DROP COLUMN restarts,
          DROP COLUMN email_sent_at,
          DROP COLUMN text_segments,
          DROP COLUMN text_sent_at,
          DROP COLUMN email_status,
          DROP COLUMN text_status,
          DROP COLUMN step,
          DROP COLUMN steps,
          DROP COLUMN agent_id,
          DROP COLUMN kind
        """)
