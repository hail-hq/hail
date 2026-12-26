"""Hail buys a number once its verification is approved, and the
workspace's first new number gets the setup chosen at onboarding.

1. ``number_offers`` gains the columns of a purchase that waits for an
   approval: ``buy_when_approved_at`` (when the workspace asked; NULL for an
   ordinary quote), ``buy_subject_type`` (who the number is registered for),
   ``buy_agreed_cents`` (setup plus first month the workspace agreed to, the
   most an automatic purchase spends) and ``buy_stopped_at`` with
   ``buy_stopped_reason`` (Hail gave up: the number and every like it are
   gone or dearer, credits stayed short, or no verification was filed).
   A quote already holds the
   number, its carrier, price and place, and ``number_id`` marks it bought,
   so the waiting purchase extends it (no new table).

2. ``onboarding_setups``: one row per workspace with the choices made in
   onboarding (``choices``, read by the website only), and the call flow
   and texts agent the workspace's first number with no call flow gets when
   it becomes active (``number_flow``, ``number_sms_agent_id``), with the
   number it went to (``applied_number_id``, ``applied_at``), and the time
   from which numbers count (``number_not_before``).
   Tables checked: ``organization_call_settings`` holds call settings that
   apply to every call of a workspace, not onboarding choices or a one-time
   setup for one number; ``call_flows`` holds the flow of one existing
   number (``phone_number_id`` is NOT NULL and unique) and every reader
   assumes that; ``number_offers`` holds quotes, which a number picked later
   does not have; ``welcome_calls`` holds the signup welcome call;
   ``organizations`` lives in the website's tables and keeps entity fields
   only. None holds a workspace's onboarding setup, so it gets a table.

3. ``carrier_verifications`` gains ``filed_quote_id`` and ``filed_e164``: the
   number a number verification was filed for. A waiting purchase buys with
   the approval filed for it, so the number is registered to the person or
   company named there. The answers in ``provider_refs`` hold the quote too,
   but they are deleted at the approval. Filled here for the verifications
   whose answers are still kept.

Revision ID: 0121
Revises: 0120
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0121"
down_revision: str | None = "0120"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "number_offers",
        sa.Column("buy_when_approved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "number_offers", sa.Column("buy_subject_type", sa.Text(), nullable=True)
    )
    op.add_column(
        "number_offers", sa.Column("buy_agreed_cents", sa.Integer(), nullable=True)
    )
    op.add_column(
        "number_offers",
        sa.Column("buy_stopped_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "number_offers", sa.Column("buy_stopped_reason", sa.Text(), nullable=True)
    )
    # No foreign key: a quote may be purged long before its verification.
    op.add_column(
        "carrier_verifications",
        sa.Column("filed_quote_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "carrier_verifications", sa.Column("filed_e164", sa.Text(), nullable=True)
    )
    # Verifications filed before this: the quote is in the kept answers,
    # which a carrier's approval deletes. A quote purged since leaves only
    # its id; a value that is not a UUID is skipped.
    op.execute(
        "UPDATE carrier_verifications"
        " SET filed_quote_id = (provider_refs->'application'->>'quote_id')::uuid"
        " WHERE purpose = 'number' AND CASE WHEN"
        " provider_refs->'application'->>'quote_id'"
        " ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' THEN true ELSE false END"
    )
    op.execute(
        "UPDATE carrier_verifications AS v SET filed_e164 = o.offer->>'e164'"
        " FROM number_offers AS o"
        " WHERE o.id = v.filed_quote_id AND o.organization_id = v.organization_id"
    )
    op.create_check_constraint(
        "number_offers_buy_check",
        "number_offers",
        "(buy_when_approved_at IS NULL) = (buy_subject_type IS NULL)"
        " AND (buy_when_approved_at IS NULL) = (buy_agreed_cents IS NULL)"
        " AND (buy_subject_type IS NULL OR buy_subject_type IN ('person','business'))"
        " AND (buy_agreed_cents IS NULL OR buy_agreed_cents >= 0)"
        " AND (buy_stopped_at IS NULL) = (buy_stopped_reason IS NULL)"
        " AND (buy_stopped_at IS NULL OR buy_when_approved_at IS NOT NULL)"
        " AND (buy_stopped_reason IS NULL"
        " OR buy_stopped_reason IN ('unavailable','credits','expired','owned','failed'))",
    )
    op.create_index(
        "ix_number_offers_buy_waiting",
        "number_offers",
        ["organization_id"],
        postgresql_where=sa.text(
            "buy_when_approved_at IS NOT NULL AND buy_stopped_at IS NULL"
            " AND number_id IS NULL"
        ),
    )
    op.create_table(
        "onboarding_setups",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "choices",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("number_flow", postgresql.JSONB(), nullable=True),
        sa.Column(
            "number_sms_agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "applied_number_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("phone_numbers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        # Numbers bought from this time on count: set when a purchase Hail
        # buys on approval, which the setup waited for, ends (bought or
        # stopped), so a purged or cancelled quote never moves the setup.
        sa.Column("number_not_before", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "number_flow IS NULL OR jsonb_typeof(number_flow) = 'object'",
            name="onboarding_setups_number_flow_check",
        ),
    )


def downgrade() -> None:
    op.drop_table("onboarding_setups")
    op.drop_index("ix_number_offers_buy_waiting", table_name="number_offers")
    op.drop_constraint("number_offers_buy_check", "number_offers", "check")
    op.drop_column("carrier_verifications", "filed_e164")
    op.drop_column("carrier_verifications", "filed_quote_id")
    for column in (
        "buy_stopped_reason",
        "buy_stopped_at",
        "buy_agreed_cents",
        "buy_subject_type",
        "buy_when_approved_at",
    ):
        op.drop_column("number_offers", column)
