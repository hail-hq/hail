"""Add call flow and phone check tables, and move routed numbers into flows.

A number gets a call flow: a small graph (``start``, ``agent``, ``ring``,
``end`` nodes joined by edges) instead of one agent. A phone Hail forwards
or hands a call to needs a verified ``phone_checks`` row once.

Tables checked first:
- ``phone_numbers``: holds ``voice_agent_id``, one agent per number. A graph
  does not fit in columns, and routing state stays out of the entity
  table.
- ``agent_handover_contacts``: an ordered list of phones per agent. It has
  no node or edge, and its owner is an agent, not a number.
- ``email_forward_targets``: verified email forward destinations. It proves
  ownership with a link: a public confirm route finds a row by its token
  alone, and a global unique index covers that token. A 6-digit phone code
  must never pass through that public route, so phone checks need their
  own table.
- ``sms_trial_phones``: one phone per workspace for trial texts, with
  texting consent fields. Forward targets need no texting consent.
- ``sip_connections``: holds the ownership check of a connected phone
  system, per connection, not per phone.
None fits, so new tables.

Other changes:
- ``call_legs.role`` CHECK also allows ``forward`` (a leg dialed by a
  forward ring).

Data move:
- Every workspace number with a voice agent (not released or failed) gets
  a flow ``start -> agent`` (version 1). ``voice_agent_id`` is not changed.
  A pool number (no workspace) gets none: a flow needs a workspace.
- Every phone of an existing handover contact (a contact's phone, or a
  member's phone) gets a verified ``phone_checks`` row with method
  ``existing``, one per workspace and phone. The ``users`` read is skipped
  when that table is absent (a self-host).

Downgrade drops the five tables, so flows and phone checks are lost, and
restores the old ``call_legs.role`` CHECK. It fails while ``forward`` legs
exist: remove those rows first.

Revision ID: 0102
Revises: 0101
"""

from __future__ import annotations

from alembic import op

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels = None
depends_on = None

E164 = r"^\+[1-9][0-9]{6,14}$"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE call_flows (
          id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          organization_id    UUID NOT NULL,
          phone_number_id    UUID NOT NULL,
          layout             JSONB NOT NULL DEFAULT '{}'::jsonb,
          show_caller_number BOOLEAN NOT NULL DEFAULT false,
          recording_enabled  BOOLEAN NOT NULL DEFAULT false,
          language           TEXT NOT NULL DEFAULT 'en',
          version            INTEGER NOT NULL DEFAULT 1,
          created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
          updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
          CONSTRAINT call_flows_phone_number_id_fkey
            FOREIGN KEY (phone_number_id) REFERENCES phone_numbers(id)
            ON DELETE CASCADE,
          CONSTRAINT call_flows_phone_number_id_key UNIQUE (phone_number_id)
        )
        """)
    op.execute("""
        CREATE TABLE call_flow_nodes (
          id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          flow_id      UUID NOT NULL,
          key          TEXT NOT NULL,
          kind         TEXT NOT NULL,
          agent_id     UUID,
          ring_seconds SMALLINT,
          answer_check TEXT,
          CONSTRAINT call_flow_nodes_flow_id_fkey
            FOREIGN KEY (flow_id) REFERENCES call_flows(id) ON DELETE CASCADE,
          CONSTRAINT call_flow_nodes_agent_id_fkey
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE SET NULL,
          CONSTRAINT call_flow_nodes_flow_key_uq UNIQUE (flow_id, key),
          CONSTRAINT call_flow_nodes_flow_id_uq UNIQUE (flow_id, id),
          CONSTRAINT call_flow_nodes_kind_check
            CHECK (kind IN ('start','agent','ring','end')),
          CONSTRAINT call_flow_nodes_ring_seconds_check
            CHECK (ring_seconds BETWEEN 10 AND 60),
          CONSTRAINT call_flow_nodes_answer_check_check
            CHECK (answer_check IN ('press_1','detect')),
          CONSTRAINT call_flow_nodes_settings_check
            CHECK ((agent_id IS NULL OR kind = 'agent')
              AND ((ring_seconds IS NOT NULL AND answer_check IS NOT NULL)
                   = (kind = 'ring'))
              AND ((ring_seconds IS NULL AND answer_check IS NULL)
                   = (kind <> 'ring')))
        )
        """)
    op.execute(
        "CREATE UNIQUE INDEX call_flow_nodes_one_start ON call_flow_nodes (flow_id)"
        " WHERE kind = 'start'"
    )
    op.execute("CREATE INDEX call_flow_nodes_agent_idx ON call_flow_nodes (agent_id)")
    op.execute("""
        CREATE TABLE call_flow_edges (
          flow_id UUID NOT NULL,
          from_id UUID NOT NULL,
          to_id   UUID NOT NULL,
          kind    TEXT NOT NULL,
          CONSTRAINT call_flow_edges_pkey PRIMARY KEY (from_id, kind),
          CONSTRAINT call_flow_edges_from_fk
            FOREIGN KEY (flow_id, from_id)
            REFERENCES call_flow_nodes (flow_id, id) ON DELETE CASCADE,
          CONSTRAINT call_flow_edges_to_fk
            FOREIGN KEY (flow_id, to_id)
            REFERENCES call_flow_nodes (flow_id, id) ON DELETE CASCADE,
          CONSTRAINT call_flow_edges_flow_id_fkey
            FOREIGN KEY (flow_id) REFERENCES call_flows(id) ON DELETE CASCADE,
          CONSTRAINT call_flow_edges_kind_check
            CHECK (kind IN ('next','handover','no_answer','failed'))
        )
        """)
    op.execute("CREATE INDEX call_flow_edges_to_idx ON call_flow_edges (to_id)")
    op.execute("""
        CREATE TABLE call_flow_targets (
          id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          node_id    UUID NOT NULL,
          contact_id UUID,
          user_id    UUID,
          position   SMALLINT NOT NULL,
          CONSTRAINT call_flow_targets_node_id_fkey
            FOREIGN KEY (node_id) REFERENCES call_flow_nodes(id) ON DELETE CASCADE,
          CONSTRAINT call_flow_targets_contact_id_fkey
            FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE CASCADE,
          CONSTRAINT call_flow_targets_one_target
            CHECK (num_nonnulls(contact_id, user_id) = 1)
        )
        """)
    op.execute("CREATE INDEX call_flow_targets_node_idx ON call_flow_targets (node_id)")
    op.execute(
        "CREATE INDEX call_flow_targets_contact_idx ON call_flow_targets (contact_id)"
    )
    # A ring step rings each person once.
    op.execute(
        "CREATE UNIQUE INDEX call_flow_targets_node_contact_key"
        " ON call_flow_targets (node_id, contact_id) WHERE contact_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX call_flow_targets_node_user_key"
        " ON call_flow_targets (node_id, user_id) WHERE user_id IS NOT NULL"
    )
    op.execute(f"""
        CREATE TABLE phone_checks (
          id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          organization_id UUID NOT NULL,
          phone_e164      TEXT NOT NULL,
          method          TEXT NOT NULL,
          code_hash       TEXT,
          code_expires_at TIMESTAMPTZ,
          code_attempts   SMALLINT NOT NULL DEFAULT 0,
          send_log        JSONB NOT NULL DEFAULT '[]'::jsonb,
          verified_at     TIMESTAMPTZ,
          stopped_at      TIMESTAMPTZ,
          shared_sender_at TIMESTAMPTZ,
          created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
          updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
          CONSTRAINT phone_checks_org_phone_uq UNIQUE (organization_id, phone_e164),
          CONSTRAINT phone_checks_method_check
            CHECK (method IN ('sms','call','existing')),
          CONSTRAINT phone_checks_e164_check CHECK (phone_e164 ~ '{E164}')
        )
        """)
    op.execute("CREATE INDEX phone_checks_phone_idx ON phone_checks (phone_e164)")
    # 'shared_sms': a STOP to Hail's shared texting number. A platform-wide
    # row (no workspace) that only texts from that number check, so it
    # outlives any workspace and never blocks a workspace's own numbers.
    op.execute("ALTER TABLE suppressions DROP CONSTRAINT suppressions_channel_check")
    op.execute(
        "ALTER TABLE suppressions ADD CONSTRAINT suppressions_channel_check"
        " CHECK (channel IN ('voice','email','sms','all','shared_sms'))"
    )

    op.execute("ALTER TABLE call_legs DROP CONSTRAINT call_legs_role_check")
    op.execute(
        "ALTER TABLE call_legs ADD CONSTRAINT call_legs_role_check"
        " CHECK (role IN ('call','handover','forward'))"
    )

    # Data move: every routed number gets a one-agent flow.
    op.execute("""
        WITH f AS (
          INSERT INTO call_flows (organization_id, phone_number_id)
          SELECT organization_id, id FROM phone_numbers
          WHERE voice_agent_id IS NOT NULL
            AND organization_id IS NOT NULL
            AND provisioning_state NOT IN ('released', 'failed')
          RETURNING id, phone_number_id
        ), s AS (
          INSERT INTO call_flow_nodes (flow_id, key, kind)
          SELECT id, 'start', 'start' FROM f
          RETURNING id, flow_id
        ), a AS (
          INSERT INTO call_flow_nodes (flow_id, key, kind, agent_id)
          SELECT f.id, 'agent', 'agent', p.voice_agent_id
          FROM f JOIN phone_numbers p ON p.id = f.phone_number_id
          RETURNING id, flow_id
        )
        INSERT INTO call_flow_edges (flow_id, from_id, to_id, kind)
        SELECT s.flow_id, s.id, a.id, 'next' FROM s JOIN a ON a.flow_id = s.flow_id
        """)
    # Data move: the phones of existing handover contacts count as checked.
    op.execute(f"""
        INSERT INTO phone_checks (organization_id, phone_e164, method, verified_at)
        SELECT DISTINCT ag.organization_id, c.phone_e164, 'existing', now()
        FROM agent_handover_contacts h
        JOIN agents ag ON ag.id = h.agent_id
        JOIN contacts c ON c.id = h.contact_id
        WHERE c.phone_e164 ~ '{E164}'
        ON CONFLICT DO NOTHING
        """)
    op.execute(f"""
        DO $$
        BEGIN
          IF to_regclass('users') IS NOT NULL
             AND to_regclass('members') IS NOT NULL THEN
            INSERT INTO phone_checks
              (organization_id, phone_e164, method, verified_at)
            SELECT DISTINCT ag.organization_id, u.phone_number, 'existing', now()
            FROM agent_handover_contacts h
            JOIN agents ag ON ag.id = h.agent_id
            JOIN users u ON u.id = h.user_id
            JOIN members m ON m.user_id = h.user_id
              AND m.organization_id = ag.organization_id
            WHERE u.phone_number ~ '{E164}'
            ON CONFLICT DO NOTHING;
          END IF;
        END $$
        """)


def downgrade() -> None:
    op.execute("DELETE FROM suppressions WHERE channel = 'shared_sms'")
    op.execute("ALTER TABLE suppressions DROP CONSTRAINT suppressions_channel_check")
    op.execute(
        "ALTER TABLE suppressions ADD CONSTRAINT suppressions_channel_check"
        " CHECK (channel IN ('voice','email','sms','all'))"
    )
    op.execute("ALTER TABLE call_legs DROP CONSTRAINT call_legs_role_check")
    op.execute(
        "ALTER TABLE call_legs ADD CONSTRAINT call_legs_role_check"
        " CHECK (role IN ('call','handover'))"
    )
    op.execute("DROP TABLE phone_checks")
    op.execute("DROP TABLE call_flow_targets")
    op.execute("DROP TABLE call_flow_edges")
    op.execute("DROP TABLE call_flow_nodes")
    op.execute("DROP TABLE call_flows")
