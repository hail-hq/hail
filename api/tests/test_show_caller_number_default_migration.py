"""A new call flow shows the caller's number; saved flows keep theirs."""

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

pytestmark = pytest.mark.recreate_schema
spec = importlib.util.spec_from_file_location(
    "show_caller_number_default_migration",
    Path(__file__).parents[1]
    / "migrations/versions/0104_show_caller_number_default.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def _run(fn_name):
    def apply(sync):
        migration.op = Operations(MigrationContext.configure(sync))
        getattr(migration, fn_name)()

    return apply


async def _default(conn) -> str:
    return (
        await conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns"
                " WHERE table_name = 'call_flows'"
                " AND column_name = 'show_caller_number'"
            )
        )
    ).scalar_one()


async def test_default_flips_and_back(db):
    async with db.begin() as conn:
        await conn.run_sync(_run("downgrade"))
        assert await _default(conn) == "false"
        await conn.run_sync(_run("upgrade"))
        assert await _default(conn) == "true"
