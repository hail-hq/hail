"""Integrations: a workspace's sign-in to its own tools (Zendesk first).

Nango keeps the credentials; Hail keeps Nango's ids and the account name
(hailhq.core.integrations).

Tables checked first:

* ``org_provider_configs``: the workspace's own LLM, speech-to-text and
  text-to-speech keys, one row per pipeline layer, with the key encrypted in
  Hail. A connection is not a pipeline layer and holds no key in Hail.
* ``sip_connections``: the workspace's phone system (SIP trunk credentials,
  LiveKit trunk ids). A different kind of record.
* ``agent_http_tools``: one agent's own HTTP endpoints. A connection belongs
  to the workspace and is shared by many agents.
* ``organization_knowledge``: knowledge base limits. Not a connection.

None holds a sign-in to a third-party tool, so ``integration_connections``
is new.

Which agents use it is a setting of the agent, like ``agents.knowledge``:
``agents.integration_tools`` names the tools it turns on. It is apart from
``agents.tools`` because ``tools`` NULL means every built-in tool, now and
later; folding opt-in tools into it would turn that agent's NULL into a
fixed list that misses built-in tools added later.

No FK to ``organizations``: it lives in the billing site's schema, and hail
tables never reference it (see the contacts migration).

Revision ID: 0096
Revises: 0095
"""

from __future__ import annotations

from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE integration_connections (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          organization_id UUID NOT NULL,
          provider TEXT NOT NULL
            CONSTRAINT integration_connections_provider_check
            CHECK (provider IN ('zendesk')),
          auth_method TEXT NOT NULL
            CONSTRAINT integration_connections_auth_method_check
            CHECK (auth_method IN ('oauth', 'api_token')),
          nango_integration TEXT NOT NULL,
          nango_connection_id TEXT NOT NULL,
          account TEXT NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          CONSTRAINT integration_connections_org_provider_uq
            UNIQUE (organization_id, provider),
          CONSTRAINT integration_connections_nango_uq
            UNIQUE (nango_integration, nango_connection_id)
        )
        """)
    op.execute(
        "ALTER TABLE agents ADD COLUMN integration_tools TEXT[] NOT NULL DEFAULT '{}'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN integration_tools")
    op.execute("DROP TABLE integration_connections")
