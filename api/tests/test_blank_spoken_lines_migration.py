import importlib.util
import io
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

pytestmark = pytest.mark.recreate_schema

spec = importlib.util.spec_from_file_location(
    "blank_spoken_lines_migration",
    Path(__file__).parents[1]
    / "migrations/versions/0105_blank_spoken_lines_to_null.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


async def test_blank_greetings_and_ai_lines_become_null(db, monkeypatch):
    org_blank, org_text = uuid.uuid4(), uuid.uuid4()
    async with db.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO agents (organization_id, name, system_prompt, "
                "first_message, ai_disclosure_line) VALUES "
                "(:blank, 'a', 'x', '   ', E' \\t\\n'), "
                "(:blank, 'b', 'x', '', ''), "
                "(:blank, 'd', 'x', E'\\u00a0', E'\\u3000 '), "
                "(:text, 'c', 'x', ' Hi! ', 'This call uses an AI assistant.')"
            ),
            {"blank": org_blank, "text": org_text},
        )
        await connection.execute(
            text(
                "INSERT INTO organization_call_settings "
                "(organization_id, ai_disclosure_line) VALUES "
                "(:blank, '  '), (:text, 'An AI assistant for {org}.')"
            ),
            {"blank": org_blank, "text": org_text},
        )

        def go(sync):
            monkeypatch.setattr(
                migration, "op", Operations(MigrationContext.configure(sync))
            )
            migration.upgrade()

        await connection.run_sync(go)

        agents = (
            await connection.execute(
                text(
                    "SELECT name, first_message, ai_disclosure_line FROM agents "
                    "WHERE organization_id IN (:blank, :text) ORDER BY name"
                ),
                {"blank": org_blank, "text": org_text},
            )
        ).all()
        assert [tuple(r) for r in agents] == [
            ("a", None, None),
            ("b", None, None),
            ("c", " Hi! ", "This call uses an AI assistant."),
            ("d", None, None),
        ]
        lines = (
            await connection.execute(
                text(
                    "SELECT organization_id, ai_disclosure_line "
                    "FROM organization_call_settings "
                    "WHERE organization_id IN (:blank, :text)"
                ),
                {"blank": org_blank, "text": org_text},
            )
        ).all()
        assert dict(lines) == {
            org_blank: None,
            org_text: "An AI assistant for {org}.",
        }


def test_offline_sql_is_printable(monkeypatch):
    """The deploy prints ``alembic upgrade head --sql``: no raw control or
    Unicode space characters in it."""
    out = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out}
    )
    monkeypatch.setattr(migration, "op", Operations(context))
    migration.upgrade()
    sql = out.getvalue()
    assert sql.isascii()
    assert all(c.isprintable() or c == "\n" for c in sql)
    for table, column in (
        ("agents", "first_message"),
        ("agents", "ai_disclosure_line"),
        ("organization_call_settings", "ai_disclosure_line"),
    ):
        assert f"UPDATE {table} SET {column} = NULL WHERE btrim({column}," in sql
