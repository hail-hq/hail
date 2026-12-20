"""Shared pytest fixtures for the Hail workspace.

Import the fixtures you need from here in each package's ``conftest.py``::

    from hailhq.core.testing.fixtures import async_session, database_schemas, database_url, db, session_factory  # noqa: F401
"""

from __future__ import annotations

import asyncio
import os
import uuid
import warnings
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import datetime, timezone

import pytest
from hailhq.core import db as core_db
from hailhq.core.db import to_async_url
from hailhq.core.models import OrganizationMember, User
from sqlalchemy import Table
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Hosts a test database may run on: this machine (a local Postgres, the
# testcontainers one, CI's service container). The fixtures drop, create and
# truncate every table, so a ``DATABASE_URL`` left in the shell from a
# deployment's ``.env`` must never reach them.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _local_only(url: str) -> str:
    """``url``, or a stopped test run when its host is not this machine."""
    parsed = make_url(url)
    # A connection service (``?service=`` or ``PGSERVICE``) names its host in
    # a file this check does not read, so it cannot prove the host is local.
    if parsed.query.get("service") or os.environ.get("PGSERVICE"):
        pytest.exit(
            "DATABASE_URL uses a connection service, so the tests cannot check "
            "that its host is this machine: the tests drop and truncate every "
            "table. Give the local host in the URL instead.",
            returncode=2,
        )

    def _values(key: str) -> list[str]:
        # A query key given twice comes back as a tuple: check every value.
        value = parsed.query.get(key) or ()
        return [value] if isinstance(value, str) else list(value)

    # libpq also reads the host from ``?host=``; ``PGHOST`` fills in a URL with
    # no host. ``hostaddr`` (or ``PGHOSTADDR``) overrides the host for psycopg,
    # but asyncpg (the async fixtures, which also drop and truncate) ignores
    # it and connects to the host. So both must be this machine.
    env_hostaddr = os.environ.get("PGHOSTADDR")
    host = ",".join(
        (_values("host") or [parsed.host or os.environ.get("PGHOST") or "localhost"])
        + (_values("hostaddr") or ([env_hostaddr] if env_hostaddr else []))
    ).lower()
    hosts = [
        "localhost" if h.startswith("/") else h  # a socket dir is this machine
        for h in (part.strip() for part in host.split(","))
    ]
    if any(h not in _LOCAL_HOSTS for h in hosts):
        pytest.exit(
            f"DATABASE_URL points at {host!r}, not this machine: the tests drop "
            "and truncate every table. Unset it, or point it at a local test "
            "database.",
            returncode=2,
        )
    return url


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    """Resolve the test database URL.

    Honors a pre-set ``DATABASE_URL`` (e.g. CI's Postgres service
    container); otherwise spins up a session-scoped testcontainers
    Postgres so local dev works with no extra setup.
    """
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        yield _local_only(env_url)
        return

    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:0.8.0-pg16") as pg:
        yield pg.get_connection_url().replace("psycopg2", "psycopg")


@pytest.fixture(scope="session")
def database_schemas() -> set[str]:
    """Databases initialized for this pytest session (no cross-run cache)."""
    return set()


def prepare_database(
    conn: Connection,
    database_url: str,
    database_schemas: set[str],
    *,
    recreate: bool = False,
) -> None:
    """Keep real commits/concurrent sessions, but avoid per-test schema DDL.

    Tests that change schema must use ``pytest.mark.recreate_schema``. They
    get a fresh schema and invalidate it for the following test as well.
    Migration fixtures that bypass this helper must invalidate the cache.
    """
    from hailhq.core.models import Base

    # A test can leave a connection open inside a transaction (a background
    # task cut off when its event loop closed). Its locks would make the
    # reset below wait forever, so end every other session on this test
    # database first (each test's engine is disposed by now), and name the
    # ones that were mid-transaction. The lock timeout turns any other lock
    # wait into an error within seconds.
    conn.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
    ended = conn.exec_driver_sql(
        "WITH stale AS MATERIALIZED (SELECT pid, state, query"
        " FROM pg_stat_activity WHERE datname = current_database()"
        " AND backend_type = 'client backend' AND pid <> pg_backend_pid())"
        " SELECT state, left(query, 200) FROM stale"
        " WHERE pg_terminate_backend(pid, 5000)"
    ).all()
    for state, query in ended:
        if state != "idle":
            warnings.warn(
                f"ended a database session an earlier test left {state}: {query}",
                stacklevel=1,
            )
    if recreate or database_url not in database_schemas:
        database_schemas.discard(database_url)
        conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pgcrypto;")
        # knowledge_pieces.embedding (pgvector image, see docker-compose.local.yml).
        conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector;")
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)
    else:
        _empty_tables(conn, Base.metadata.sorted_tables)
    if not recreate:
        database_schemas.add(database_url)


def _empty_tables(conn: Connection, tables: list[Table]) -> None:
    """Delete every row, as fast as possible: this runs before every DB test.

    TRUNCATE gives each table a new file, so it costs the same for an empty
    table as for a full one, and it truncates every table each time. DELETE on
    the few rows a test writes is several times faster. With
    ``session_replication_role = replica`` (this transaction only) foreign keys
    and triggers stay off, so the order does not matter and no trigger writes a
    row while the tables are emptied (deleting an ``email_domains`` row records
    a retired address, for example). Only a superuser may set it, as in CI and
    the testcontainers database; for any other user the tables are truncated.
    The schema has no sequences, so there is no identity to restart.
    """
    names = [conn.dialect.identifier_preparer.format_table(t) for t in tables]
    if conn.exec_driver_sql("SHOW is_superuser").scalar() != "on":
        conn.exec_driver_sql(
            f"TRUNCATE TABLE {', '.join(names)} RESTART IDENTITY CASCADE"
        )
        return
    conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
    # One round trip for every table.
    deletes = " ".join(f"DELETE FROM {name};" for name in names)
    conn.exec_driver_sql(f"DO $$ BEGIN {deletes} END $$")
    conn.exec_driver_sql("SET LOCAL session_replication_role = DEFAULT")


@pytest.fixture()
async def db(
    database_url: str,
    database_schemas: set[str],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[AsyncEngine, None]:
    """Fresh async engine with empty tables; patches the global sessionmaker.

    Base fixture for all async DB tests. ``async_session`` and
    ``session_factory`` compose on top of this.
    """
    engine = create_async_engine(to_async_url(database_url))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                prepare_database,
                database_url,
                database_schemas,
                recreate=request.node.get_closest_marker("recreate_schema") is not None,
            )

        monkeypatch.setattr(
            core_db, "_sessionmaker", async_sessionmaker(engine, expire_on_commit=False)
        )
        monkeypatch.setattr(
            core_db,
            "_independent_sessionmaker",
            async_sessionmaker(engine, expire_on_commit=False),
        )
        monkeypatch.setattr(
            core_db,
            "_background_sessionmaker",
            async_sessionmaker(engine, expire_on_commit=False),
        )

        yield engine
    finally:
        # Background transactions must release locks before the next reset.
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await engine.dispose()


@pytest.fixture()
async def fresh_db_pools(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[None]:
    """Empty production pools on the test database, disposed afterwards.

    Pool settings start at their code defaults, so an ambient
    ``DATABASE_POOL_SIZE`` cannot change a test. When a test also uses
    ``db``, it starts first, so these pools replace the sessionmakers it
    installs whatever the argument order.
    """
    from hailhq.core.config import Settings

    if "db" in request.fixturenames:
        request.getfixturevalue("db")

    for name in (
        "_engine",
        "_sessionmaker",
        "_independent_engine",
        "_independent_sessionmaker",
        "_background_engine",
        "_background_sessionmaker",
    ):
        monkeypatch.setattr(core_db, name, None)
    monkeypatch.setattr(core_db.settings, "database_url", database_url)
    for name in ("database_pool_size", "database_max_overflow"):
        monkeypatch.setattr(core_db.settings, name, Settings.model_fields[name].default)
    monkeypatch.setattr(core_db, "telemetry_enabled", lambda: False)
    try:
        yield
    finally:
        await core_db.dispose_engine()


@pytest.fixture()
def session_factory(db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Async session factory backed by the test engine."""
    return async_sessionmaker(db, expire_on_commit=False)


@pytest.fixture()
async def async_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """A per-test ``AsyncSession`` against empty tables.

    Also installs the test sessionmaker as ``hailhq.core.db._sessionmaker``
    and the independent and background sessionmakers, so production
    ``session_scope()`` and ``independent_session_scope()`` callers (audit,
    usage, idempotency, voicebot event writes) talk to the test database
    without any FastAPI dep override.

    The ``db`` fixture handles the schema setup and sessionmaker patch.
    """
    async with session_factory() as session:
        yield session


async def seed_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    name: str,
    email: str,
    phone: str | None = None,
    role: str = "member",
) -> uuid.UUID:
    """Insert a users + members row for contacts-union tests.

    Shared by api/tests/test_contacts_api.py, api/tests/test_contacts_core.py,
    and voicebot/tests/test_agent.py — previously three near-identical local
    copies. ``created_at`` is stamped explicitly (rather than left to a
    server default) so seeded members sort predictably relative to
    manual-contact rows created moments later in the same test.
    """
    uid = uuid.uuid4()
    session.add(
        User(
            id=uid,
            name=name,
            email=email,
            phone_number=phone,
            created_at=datetime.now(timezone.utc),
        )
    )
    session.add(
        OrganizationMember(
            id=uuid.uuid4(),
            organization_id=org_id,
            user_id=uid,
            role=role,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()
    return uid
