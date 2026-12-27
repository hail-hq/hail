"""0123: a purchase on approval names the agent its number gets."""

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect

from .test_buy_number_on_approval_migration import _run
from .test_buy_number_on_approval_migration import migration as runner

pytestmark = pytest.mark.recreate_schema

spec = importlib.util.spec_from_file_location(
    "pending_purchase_agent_migration",
    Path(__file__).parents[1] / "migrations/versions/0123_pending_purchase_agent.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


async def _columns(db) -> set[str]:
    async with db.begin() as connection:
        return await connection.run_sync(
            lambda sync: {c["name"] for c in inspect(sync).get_columns("number_offers")}
        )


async def test_down_then_up(db) -> None:
    assert "buy_connect_agent_id" in await _columns(db)

    def step(fn):
        def go():
            # ``_run`` binds alembic's ``op`` on the module it was written for.
            migration.op = runner.op
            fn()

        return go

    await _run(db, step(migration.downgrade))
    assert "buy_connect_agent_id" not in await _columns(db)
    await _run(db, step(migration.upgrade))
    assert "buy_connect_agent_id" in await _columns(db)
