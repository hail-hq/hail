"""0127: a purchase on approval keeps the call flow its number gets."""

import importlib.util
import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from .test_buy_number_on_approval_migration import _run
from .test_buy_number_on_approval_migration import migration as runner

pytestmark = pytest.mark.recreate_schema

spec = importlib.util.spec_from_file_location(
    "pending_purchase_call_flow_migration",
    Path(__file__).parents[1]
    / "migrations/versions/0127_pending_purchase_call_flow.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


async def _has_column(db) -> bool:
    async with db.begin() as connection:
        return await connection.run_sync(
            lambda sync: "buy_call_flow"
            in {c["name"] for c in inspect(sync).get_columns("number_offers")}
        )


async def _insert(db, flow, owes) -> None:
    async with db.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO number_offers (id, organization_id, offer, expires_at,"
                " buy_when_approved_at, buy_subject_type, buy_agreed_cents,"
                " buy_agent_owes, buy_call_flow) VALUES (:id, :id, '{}', now(),"
                " now(), 'person', 250, CAST(:owes AS text[]), CAST(:flow AS jsonb))"
            ),
            {"id": uuid.uuid4(), "owes": owes, "flow": json.dumps(flow)},
        )


async def test_down_then_up(db) -> None:
    assert await _has_column(db)

    def step(fn):
        def go():
            # ``_run`` binds alembic's ``op`` on the module it was written for.
            migration.op = runner.op
            fn()

        return go

    await _run(db, step(migration.downgrade))
    assert not await _has_column(db)
    await _run(db, step(migration.upgrade))
    assert await _has_column(db)
    # With calls owed and no agent. Never without calls owed, or as no object.
    await _insert(db, {"nodes": []}, ["voice"])
    for flow, owes in (({}, ["sms"]), ({}, []), ({}, None), ([], ["voice"])):
        with pytest.raises(IntegrityError):
            await _insert(db, flow, owes)
