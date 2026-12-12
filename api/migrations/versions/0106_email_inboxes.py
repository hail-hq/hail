"""Email inboxes: several named addresses on one email domain, each with its
own agent.

An email inbox is ``<workspace>+<name>@<base>`` on the hail-mail address, or
``<name>@<domain>`` on a custom domain. Mail to it goes to the email inbox's
agent under its own scope (``members`` or ``anyone``). Mail to any other
address on the domain still goes to the domain's agent.

Tables checked first:

* ``email_domains``: holds sending identities, with DNS, verification and
  forwarding columns and two unique indexes (one hail-mail row per
  organization, globally unique custom domains). An email inbox row there
  would carry empty DNS columns and change what those indexes mean.
* A JSON list on ``email_domains``: no FK to the agent (a deleted agent would
  stay named) and no uniqueness of the name.

So ``email_inboxes`` is new. ``(organization_id, email_domain_id)`` is a
composite FK to ``email_domains``, the same way ``knowledge_document_tags``
keeps its organization in step with its document; that needs a new unique
``(organization_id, id)`` on ``email_domains``. No FK to ``organizations``:
it lives in the billing site's schema, and hail tables never reference it
(see the contacts migration).

``emails.email_inbox_id`` records the email inbox an inbound email came to.
It is SET NULL when the email inbox is deleted, with a partial index so that
delete does not scan ``emails``.

Downgrade drops the column and the table, and with them every email inbox.

Revision ID: 0106
Revises: 0105
"""

from __future__ import annotations

from alembic import op

revision: str = "0106"
down_revision: str | None = "0105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE email_domains
          ADD CONSTRAINT email_domains_org_id_uq UNIQUE (organization_id, id)
        """)
    op.execute("""
        CREATE TABLE email_inboxes (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          organization_id UUID NOT NULL,
          email_domain_id UUID NOT NULL,
          local_part TEXT NOT NULL
            CONSTRAINT email_inboxes_local_part_check
            CHECK (local_part ~ '^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$'),
          email_agent_id UUID REFERENCES agents (id) ON DELETE SET NULL,
          email_agent_scope TEXT NOT NULL DEFAULT 'members'
            CONSTRAINT email_inboxes_email_agent_scope_check
            CHECK (email_agent_scope IN ('members', 'anyone')),
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          CONSTRAINT email_inboxes_email_domain_fkey
            FOREIGN KEY (organization_id, email_domain_id)
            REFERENCES email_domains (organization_id, id) ON DELETE CASCADE,
          CONSTRAINT email_inboxes_domain_local_part_uq
            UNIQUE (email_domain_id, local_part)
        )
        """)
    op.execute(
        "CREATE INDEX email_inboxes_organization_idx ON email_inboxes (organization_id)"
    )
    op.execute(
        "CREATE INDEX email_inboxes_agent_idx ON email_inboxes (email_agent_id)"
        " WHERE email_agent_id IS NOT NULL"
    )
    op.execute(
        "ALTER TABLE emails ADD COLUMN email_inbox_id UUID"
        " REFERENCES email_inboxes (id) ON DELETE SET NULL"
    )
    op.execute(
        "CREATE INDEX emails_email_inbox_idx ON emails (email_inbox_id)"
        " WHERE email_inbox_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE emails DROP COLUMN email_inbox_id")
    op.execute("DROP TABLE email_inboxes")
    op.execute("ALTER TABLE email_domains DROP CONSTRAINT email_domains_org_id_uq")
