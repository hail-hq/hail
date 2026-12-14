"""Exercise consecutive fixture resets, including committed schema changes."""

import pytest
from sqlalchemy import create_engine, text


@pytest.fixture(scope="module")
def table_oids():
    return []


@pytest.mark.parametrize("iteration", range(2))
async def test_committed_rows_are_cleared_without_recreating_tables(
    db, table_oids, iteration
):
    async with db.begin() as conn:
        oid = (
            await conn.execute(text("SELECT 'organizations'::regclass::oid"))
        ).scalar()
        if table_oids:
            assert oid == table_oids[-1]
        table_oids.append(oid)
        assert (
            await conn.execute(text("SELECT count(*) FROM organizations"))
        ).scalar() == 0
        await conn.execute(
            text(
                "INSERT INTO organizations (id, name) VALUES (gen_random_uuid(), 'test')"
            )
        )


@pytest.mark.recreate_schema
@pytest.mark.parametrize("iteration", range(2))
async def test_schema_changes_are_reset_between_marked_tests(db, iteration):
    async with db.begin() as conn:
        await conn.execute(text("SELECT name FROM organizations"))
        await conn.execute(
            text("ALTER TABLE organizations RENAME COLUMN name TO changed")
        )


async def test_schema_is_restored_after_marked_test(db):
    async with db.begin() as conn:
        assert (await conn.execute(text("SELECT name FROM organizations"))).all() == []


@pytest.fixture(scope="module")
def left_open():
    """Connections a test left in an open transaction, kept referenced so
    garbage collection cannot close them before the next reset."""
    held = []
    yield held
    for conn in held:
        conn.invalidate()
    for engine in {conn.engine for conn in held}:
        engine.dispose()


# The reset warns about the session it ends; that warning is expected here.
@pytest.mark.filterwarnings("ignore:ended a database session")
@pytest.mark.parametrize("step", ["leave a transaction open", "reset after it"])
async def test_a_transaction_left_open_does_not_block_the_next_reset(
    db, database_url, left_open, step
):
    """A background task cut off mid-transaction keeps its connection and
    its locks. The next test's reset must not wait for it."""
    async with db.begin() as conn:
        await conn.execute(text("SELECT count(*) FROM organizations"))
    if not left_open:
        conn = create_engine(database_url).connect()
        conn.execute(text("SELECT count(*) FROM organizations"))
        left_open.append(conn)
