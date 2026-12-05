import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

pytestmark = pytest.mark.recreate_schema

spec = importlib.util.spec_from_file_location(
    "number_offer_reminder_migration",
    Path(__file__).parents[1]
    / "migrations/versions/0100_number_offer_top_up_reminder.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)

COLUMNS = text(
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_name = 'number_offers' "
    "AND column_name IN ('short_of_funds_at', 'reminded_at') ORDER BY 1"
)
INDEX = text(
    "SELECT count(*) FROM pg_indexes "
    "WHERE indexname = 'ix_number_offers_awaiting_reminder'"
)


async def test_reminder_columns_go_down_and_up(db, monkeypatch):
    async with db.begin() as connection:

        def run(step):
            def go(sync):
                monkeypatch.setattr(
                    migration, "op", Operations(MigrationContext.configure(sync))
                )
                step()

            return go

        await connection.run_sync(run(migration.downgrade))
        assert (await connection.execute(COLUMNS)).all() == []
        assert (await connection.execute(INDEX)).scalar_one() == 0
        await connection.run_sync(run(migration.upgrade))
        assert [r[0] for r in (await connection.execute(COLUMNS)).all()] == [
            "reminded_at",
            "short_of_funds_at",
        ]
        assert (await connection.execute(INDEX)).scalar_one() == 1
