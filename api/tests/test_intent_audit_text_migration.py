"""0112: the model's sentences leave the audit entries of the send intent
check; its facts and every other field stay."""

import importlib.util
import uuid
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from hailhq.core.models import AuditLog
from sqlalchemy import select

spec = importlib.util.spec_from_file_location(
    "intent_audit_text_migration",
    Path(__file__).parents[1] / "migrations/versions/0112_intent_audit_text.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)

FACTS = {
    "checked": True,
    "refused": None,
    "is_marketing": False,
    "declared_type_matches": True,
    "recipient_requested_contact": "yes",
}
TEXT = {
    "reason": "Calls Sam Lee about whitening.",
    "recipient_country_rules_note": "Sam Lee asked first.",
}


async def test_only_the_models_sentences_are_removed(db, async_session) -> None:
    # Each payload before the migration, and the one it must leave.
    cases = [
        (
            {"to": "+14155550142", "compliance": {"intent": FACTS | TEXT, "a": 1}},
            {"to": "+14155550142", "compliance": {"intent": FACTS, "a": 1}},
        ),
        (
            # The refusal's own reason is Hail's fixed text: it stays.
            {"reason": "Fixed text.", "checks": {"intent": FACTS | TEXT}},
            {"reason": "Fixed text.", "checks": {"intent": FACTS}},
        ),
        ({"checks": {"intent": FACTS}}, {"checks": {"intent": FACTS}}),
        (
            {"reason": "On the list.", "checks": {"suppression_hit": True}},
            {"reason": "On the list.", "checks": {"suppression_hit": True}},
        ),
        (None, None),
    ]
    org = uuid.uuid4()
    rows = [
        AuditLog(organization_id=org, action="call.create", payload=before)
        for before, _ in cases
    ]
    async_session.add_all(rows)
    await async_session.commit()
    ids = [row.id for row in rows]

    async with db.begin() as connection:

        def go(sync):
            migration.op = Operations(MigrationContext.configure(sync))
            migration.upgrade()
            # A second run changes nothing.
            migration.upgrade()

        await connection.run_sync(go)

    async_session.expire_all()
    found = await async_session.execute(select(AuditLog.id, AuditLog.payload))
    after = {row.id: row.payload for row in found}
    assert [after[i] for i in ids] == [expected for _, expected in cases]
