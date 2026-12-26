"""0118: verifications filed before it get the number they were filed for."""

import importlib.util
import json
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

pytestmark = pytest.mark.recreate_schema

spec = importlib.util.spec_from_file_location(
    "buy_number_on_approval_migration",
    Path(__file__).parents[1] / "migrations/versions/0118_buy_number_on_approval.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


async def _run(db, step) -> None:
    async with db.begin() as connection:

        def go(sync):
            migration.op = Operations(MigrationContext.configure(sync))
            step()

        await connection.run_sync(go)


async def test_down_then_up_fills_the_filed_number(db) -> None:
    # The test schema is the models' schema: already upgraded.
    await _run(db, migration.downgrade)
    org, quote, purged = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    kept = {
        "quoted": {"application": {"quote_id": str(quote)}},
        "purged": {"application": {"quote_id": str(purged)}},
        "broken": {"application": {"quote_id": "not a uuid"}},
        "approved": {},
    }
    async with db.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO number_offers (id, organization_id, offer, expires_at)"
                " VALUES (:id, :org, CAST(:offer AS jsonb), now())"
            ),
            {"id": quote, "org": org, "offer": json.dumps({"e164": "+447700900001"})},
        )
        for name, refs in kept.items():
            await connection.execute(
                text(
                    "INSERT INTO carrier_verifications (organization_id, provider, "
                    "country_code, number_type, subject_type, purpose, state, "
                    "requirements_version, subject_name, provider_refs) VALUES "
                    "(:org, 'twilio', 'GB', 'mobile', 'person', 'number', "
                    "'submitted', '1', :name, CAST(:refs AS jsonb))"
                ),
                {"org": org, "name": name, "refs": json.dumps(refs)},
            )
    await _run(db, migration.upgrade)
    async with db.begin() as connection:
        rows = await connection.execute(
            text(
                "SELECT subject_name, filed_quote_id, filed_e164"
                " FROM carrier_verifications WHERE organization_id = :org"
            ),
            {"org": org},
        )
        filed = {name: (q, e164) for name, q, e164 in rows}
    assert filed == {
        "quoted": (quote, "+447700900001"),
        "purged": (purged, None),
        "broken": (None, None),
        "approved": (None, None),
    }
