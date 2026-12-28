"""Calls stay in their language unless someone turns following on: agents
go back to off, and the workspace gets its own switch."""

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

pytestmark = pytest.mark.recreate_schema
spec = importlib.util.spec_from_file_location(
    "caller_language_off_migration",
    Path(__file__).parents[1]
    / "migrations/versions/0126_caller_language_off_by_default.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def _run(fn_name):
    def apply(sync):
        migration.op = Operations(MigrationContext.configure(sync))
        getattr(migration, fn_name)()

    return apply


async def _default(conn, table: str) -> str | None:
    return (
        await conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns"
                " WHERE table_name = :table"
                " AND column_name = 'follow_caller_language'"
            ),
            {"table": table},
        )
    ).scalar_one_or_none()


async def test_turns_every_agent_off_and_adds_workspace_switch(db):
    org_id = uuid.uuid4()
    async with db.begin() as conn:
        await conn.run_sync(_run("downgrade"))
        assert await _default(conn, "agents") == "true"
        assert await _default(conn, "organization_call_settings") is None
        await conn.execute(
            text(
                "INSERT INTO organization_call_settings (organization_id)"
                " VALUES (:org)"
            ),
            {"org": org_id},
        )
        agent_id = (
            await conn.execute(
                text(
                    "INSERT INTO agents (organization_id, name, system_prompt)"
                    " VALUES (:org, 'Front desk', 'Help callers.') RETURNING id"
                ),
                {"org": org_id},
            )
        ).scalar_one()
        await conn.run_sync(_run("upgrade"))
        assert await _default(conn, "agents") == "false"
        assert await _default(conn, "organization_call_settings") == "false"
        assert (
            await conn.execute(
                text("SELECT follow_caller_language FROM agents WHERE id = :id"),
                {"id": agent_id},
            )
        ).scalar_one() is False
        assert (
            await conn.execute(
                text(
                    "SELECT follow_caller_language FROM organization_call_settings"
                    " WHERE organization_id = :org"
                ),
                {"org": org_id},
            )
        ).scalar_one() is False
