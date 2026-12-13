"""Migration 0108 creates email_inboxes and emails.email_inbox_id, and its
downgrade removes them."""

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.recreate_schema
spec = importlib.util.spec_from_file_location(
    "email_inboxes_migration",
    Path(__file__).parents[1] / "migrations/versions/0108_email_inboxes.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)

ORG = uuid.uuid4()


def _run(fn_name):
    def apply(sync):
        migration.op = Operations(MigrationContext.configure(sync))
        getattr(migration, fn_name)()

    return apply


async def _domain(conn) -> uuid.UUID:
    return (
        await conn.execute(
            text(
                "INSERT INTO email_domains (organization_id, kind, domain,"
                " verification_status) VALUES (:o, 'custom', :d, 'verified')"
                " RETURNING id"
            ),
            {"o": ORG, "d": f"{uuid.uuid4().hex[:8]}.example"},
        )
    ).scalar_one()


async def _inbox(conn, org, domain_id, name):
    await conn.execute(
        text(
            "INSERT INTO email_inboxes (organization_id, email_domain_id, local_part)"
            " VALUES (:o, :d, :n)"
        ),
        {"o": org, "d": domain_id, "n": name},
    )


async def _tables(conn) -> set[str]:
    rows = await conn.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    return {r[0] for r in rows}


async def test_downgrade_then_upgrade(db):
    async with db.begin() as conn:
        await conn.run_sync(_run("downgrade"))
        assert "email_inboxes" not in await _tables(conn)
        column = await conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns"
                " WHERE table_name = 'emails' AND column_name = 'email_inbox_id'"
            )
        )
        assert column.first() is None

        await conn.run_sync(_run("upgrade"))
        domain_id = await _domain(conn)
        await _inbox(conn, ORG, domain_id, "support")

    for org, name in ((ORG, "support"), (ORG, "Upper"), (uuid.uuid4(), "sales")):
        with pytest.raises(IntegrityError):
            async with db.begin() as conn:
                await _inbox(conn, org, domain_id, name)

    async with db.begin() as conn:
        # Deleting the domain takes its email inboxes.
        await conn.execute(
            text("DELETE FROM email_domains WHERE id = :d"), {"d": domain_id}
        )
        left = await conn.scalar(text("SELECT count(*) FROM email_inboxes"))
        assert left == 0
