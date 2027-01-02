"""Real-alembic migration tests for the duplicate-0003 recovery.

Two reachable starting states have to converge on the same head schema:

* Fresh DB — no alembic_version, no tables. Runs 0001..0005 in order.
* "State B" — a dev DB upgraded to head between commits 9b0bcea (May 15)
  and deb3692 (May 16) when two migrations shared revision id 0003.
  Those DBs ran the original ``0003_audit_log_api_key_id_uuid``: their
  ``audit_log.api_key_id`` is already UUID, ``alembic_version='0003'``,
  and they have **no** ``call_end_reason`` ENUM. Migration 0004 has to
  detect the missing ENUM and apply it via the idempotent guard.

Tests subprocess ``alembic`` so the production env.py is exercised end
to end. They wipe ``public`` before and after so other tests (which use
``Base.metadata.create_all`` via ``async_session``) aren't polluted by
the alembic-driven artifacts (functions, triggers, ENUMs).
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from alembic.script import ScriptDirectory
from hailhq.core.db import to_sync_url
from hailhq.core.testing.fixtures import database_url  # noqa: F401

API_DIR = Path(__file__).resolve().parents[1]


def _to_libpq_url(url: str) -> str:
    """Strip the SQLAlchemy driver suffix so libpq/psycopg accepts the URL."""
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


def _wipe_public_schema(url: str) -> None:
    """Reset the database to a truly empty state.

    ``DROP SCHEMA public CASCADE`` removes tables, sequences, types
    (including ENUMs), functions, and triggers — everything alembic
    might have created. pgcrypto stays installed at the database level.
    """
    with psycopg.connect(_to_libpq_url(to_sync_url(url)), autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute("GRANT ALL ON SCHEMA public TO public")


def _seed_website_owned_tables(url: str) -> None:
    """Stand in for the better-auth ``users`` table hail/api's migrations
    don't own (see migration 0001's header and 0029's docstring).

    In production this table already exists — better-auth's own migration
    history creates it before hail/api's migrations ever run. A real
    ``alembic upgrade head`` never hits an empty database on this front;
    only this test's from-scratch fixture does, so it must seed the same
    minimal shape 0029's ``ALTER TABLE users`` depends on. (0030 adds
    ``contacts.created_by`` with no FK to ``users`` — see 7f01779 — so it
    has no dependency on this table's shape.)
    """
    with psycopg.connect(_to_libpq_url(to_sync_url(url)), autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE users ("
            "id UUID PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL)"
        )


def _run_alembic(url: str, args: list[str]) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        check=False,
        cwd=str(API_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"alembic {' '.join(args)} failed:\nstdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )


@pytest.fixture()
def empty_db(
    database_url: str, database_schemas: set[str]  # noqa: F811
) -> Iterator[str]:
    """A wiped DB yielded to the test; wiped again on teardown.

    Invalidate the shared fixture's schema so the next ordinary DB test
    recreates the model schema after these migrations.
    """
    database_schemas.discard(database_url)
    try:
        _wipe_public_schema(database_url)
        _seed_website_owned_tables(database_url)
        yield database_url
    finally:
        _wipe_public_schema(database_url)


def _column_data_type(conn: psycopg.Connection, table: str, column: str) -> str | None:
    cur = conn.execute(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = %s AND column_name = %s",
        (table, column),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _enum_exists(conn: psycopg.Connection, name: str) -> bool:
    cur = conn.execute("SELECT 1 FROM pg_type WHERE typname = %s", (name,))
    return cur.fetchone() is not None


def _table_exists(conn: psycopg.Connection, name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (name,),
    )
    return cur.fetchone() is not None


def _constraint_exists(conn: psycopg.Connection, name: str) -> bool:
    cur = conn.execute("SELECT 1 FROM pg_constraint WHERE conname = %s", (name,))
    return cur.fetchone() is not None


def _constraint_src(conn: psycopg.Connection, name: str) -> str | None:
    """Return the Postgres-normalised CHECK expression for a named constraint."""
    cur = conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
        (name,),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _assert_head_schema(url: str) -> None:
    """Every reachable upgrade path lands here."""
    with psycopg.connect(_to_libpq_url(to_sync_url(url))) as conn:
        assert _enum_exists(conn, "call_end_reason"), "call_end_reason ENUM missing"
        end_reason_type = conn.execute(
            "SELECT udt_name FROM information_schema.columns "
            "WHERE table_name = 'calls' AND column_name = 'end_reason'"
        ).fetchone()
        assert end_reason_type is not None and end_reason_type[0] == "call_end_reason"
        assert _column_data_type(conn, "audit_log", "api_key_id") == "uuid"
        assert _constraint_exists(conn, "calls_end_reason_when_terminal")
        assert _table_exists(conn, "emails")
        assert _table_exists(conn, "email_domains")
        # The prefix-consistency CHECK landed in 0005 on sender_domains
        # and was renamed alongside the table in 0006.
        assert _constraint_exists(conn, "email_domains_prefix_kind_consistency")
        # 0007 added the inbound-email schema additions.
        assert _table_exists(conn, "email_attachments")
        assert _constraint_exists(conn, "emails_direction_check")
        assert _constraint_exists(conn, "emails_outbound_has_domain")
        # 0018 dropped the inbound-action requirement — enabling inbound no
        # longer demands a forward_to. Head schema must NOT carry the CHECK.
        assert not _constraint_exists(conn, "email_domains_inbound_action")
        # 0019 widened amount_cents to NUMERIC(14,1) to preserve 0.1c ledger
        # precision. Pin the exact type so a future migration can't regress it.
        assert _column_data_type(conn, "account_credits", "amount_cents") == "numeric"
        amount_cents_precision = conn.execute(
            "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
            "WHERE table_name = 'account_credits' AND column_name = 'amount_cents'"
        ).fetchone()
        assert amount_cents_precision == (14, 1)


def test_each_revision_number_is_used_once_in_one_chain() -> None:
    """Two branches can each add the next number. Alembic only warns, then
    runs one of the two files and skips the other."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        scripts = ScriptDirectory(str(API_DIR / "migrations"))
        assert len(scripts.get_heads()) == 1
        ids = [script.revision for script in scripts.walk_revisions()]
    assert len(ids) == len(list((API_DIR / "migrations/versions").glob("[0-9]*.py")))


def test_fresh_db_upgrade_head(empty_db: str) -> None:
    """A brand-new DB runs every migration in order and ends at the
    same shape every other path converges on."""
    _run_alembic(empty_db, ["upgrade", "head"])
    _assert_head_schema(empty_db)


def test_audit_log_flavored_0003_db_converges(empty_db: str) -> None:
    """Dev DBs that ran the old audit_log-flavored 0003 (between 9b0bcea
    and deb3692) sit at alembic_version='0003' with audit_log.api_key_id
    already UUID and **no** call_end_reason ENUM. Migration 0004's
    convergence guards must apply the missing ENUM + CHECK on the next
    ``upgrade head``."""
    # Bring the DB up to 0002 cleanly via real alembic.
    _run_alembic(empty_db, ["upgrade", "0002"])

    # Replay the OLD 0003_audit_log_api_key_id_uuid body (from 9b0bcea)
    # to land the State-B shape, then stamp alembic_version='0003' so
    # alembic believes 0003 has already been applied.
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db)), autocommit=True) as conn:
        conn.execute(
            "UPDATE audit_log SET api_key_id = NULL WHERE api_key_id = 'shared'"
        )
        conn.execute(
            "ALTER TABLE audit_log "
            "ALTER COLUMN api_key_id TYPE uuid USING api_key_id::uuid"
        )
        conn.execute("UPDATE alembic_version SET version_num = '0003'")

    # Confirm State B before the recovery: audit_log is uuid, ENUM absent.
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_data_type(conn, "audit_log", "api_key_id") == "uuid"
        assert not _enum_exists(
            conn, "call_end_reason"
        ), "test setup didn't simulate State B correctly — ENUM already present"
        assert not _constraint_exists(conn, "calls_end_reason_when_terminal")

    # The recovery itself.
    _run_alembic(empty_db, ["upgrade", "head"])
    _assert_head_schema(empty_db)


def _index_def(conn: psycopg.Connection, indexname: str) -> str | None:
    cur = conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = %s",
        (indexname,),
    )
    row = cur.fetchone()
    return row[0] if row else None


def test_provider_message_id_unique_is_outbound_only(empty_db: str) -> None:
    """After 0009 the global unique is gone; only a partial (outbound) one remains."""
    _run_alembic(empty_db, ["upgrade", "0009"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        # The old global unique constraint must be gone.
        assert not _constraint_exists(
            conn, "emails_provider_message_id_key"
        ), "global unique on provider_message_id still present after 0009"
        # A partial unique index scoped to outbound must exist.
        indexdef = _index_def(conn, "emails_provider_message_id_outbound_uq")
        assert (
            indexdef is not None
        ), "partial unique index emails_provider_message_id_outbound_uq missing"
        assert "direction" in indexdef and "outbound" in indexdef


def test_hail_mail_head_is_globally_unique(empty_db: str) -> None:
    """After 0070 a partial unique index makes hail_mail heads global —
    inbound routing matches local_prefix_workspace with no org scoping, so two
    orgs holding the same head would let one intercept the other's mail
    (even across base-domain changes)."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        indexdef = _index_def(conn, "email_domains_hail_mail_head_uq")
        assert (
            indexdef is not None
        ), "partial unique index email_domains_hail_mail_head_uq missing"
        assert "UNIQUE" in indexdef
        assert "hail_mail" in indexdef
        # 0090 moved it from local_prefix_user to local_prefix_workspace.
        assert "(local_prefix_workspace)" in indexdef
        assert _index_def(conn, "email_domains_hail_mail_prefix_uq") is None


def test_call_events_summarized_marker_is_unique(empty_db: str) -> None:
    """After 0083 a call has at most one ``summarized`` call event, so the
    call.summarized webhook cannot be sent twice."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        indexdef = _index_def(conn, "call_events_summarized_uniq")
        assert indexdef is not None, "call_events_summarized_uniq missing"
        assert "UNIQUE" in indexdef
        assert "(call_id)" in indexdef
        assert "'summarized'" in indexdef
        assert _index_def(conn, "call_events_analyzed_uniq") is None


def test_open_forward_legs_index_up_and_down(empty_db: str) -> None:
    """0107 indexes only the open forward legs by phone, for the loop
    check before each forward dial; its downgrade drops the index."""
    _run_alembic(empty_db, ["upgrade", "head"])
    url = _to_libpq_url(to_sync_url(empty_db))
    with psycopg.connect(url) as conn:
        indexdef = _index_def(conn, "call_legs_live_forward_idx")
        assert indexdef is not None, "call_legs_live_forward_idx missing"
        assert "(to_e164)" in indexdef
        assert "'forward'" in indexdef
        assert "left_at IS NULL" in indexdef
    _run_alembic(empty_db, ["downgrade", "0106"])
    with psycopg.connect(url) as conn:
        assert _index_def(conn, "call_legs_live_forward_idx") is None


def test_0083_renames_call_analyzed(empty_db: str) -> None:
    """0083 moves the old marker and claim rows and the subscriptions that
    list call.analyzed (or call.transcribed, its name before merge) to the
    call.summarized names, and the call.analyzed ones back on downgrade."""
    _run_alembic(empty_db, ["upgrade", "0082"])
    org = "11111111-1111-1111-1111-111111111111"
    url = _to_libpq_url(to_sync_url(empty_db))
    with psycopg.connect(url, autocommit=True) as conn:
        call_id = conn.execute(
            "INSERT INTO calls (organization_id, transport, voice_config)"
            " VALUES (%s, 'browser', '{}'::jsonb) RETURNING id",
            (org,),
        ).fetchone()[0]
        for kind in ("analyzing", "analyzed", "user_turn"):
            conn.execute(
                "INSERT INTO call_events (call_id, kind, payload)"
                " VALUES (%s, %s, '{}'::jsonb)",
                (call_id, kind),
            )
        sub_id = conn.execute(
            "INSERT INTO webhook_subscriptions"
            " (organization_id, target_url, secret_encrypted, event_types)"
            " VALUES (%s, 'https://example.com/h', 'x',"
            " ARRAY['call.completed', 'call.analyzed']) RETURNING id",
            (org,),
        ).fetchone()[0]
        early_id = conn.execute(
            "INSERT INTO webhook_subscriptions"
            " (organization_id, target_url, secret_encrypted, event_types)"
            " VALUES (%s, 'https://example.com/h', 'x',"
            " ARRAY['call.analyzed', 'call.transcribed']) RETURNING id",
            (org,),
        ).fetchone()[0]

    def state() -> tuple[list[str], list[str]]:
        with psycopg.connect(url) as conn:
            kinds = [
                r[0]
                for r in conn.execute(
                    "SELECT kind FROM call_events WHERE call_id = %s ORDER BY kind",
                    (call_id,),
                )
            ]
            types = conn.execute(
                "SELECT event_types FROM webhook_subscriptions WHERE id = %s",
                (sub_id,),
            ).fetchone()[0]
        return kinds, types

    _run_alembic(empty_db, ["upgrade", "0083"])
    assert state() == (
        ["summarized", "summarizing", "user_turn"],
        ["call.completed", "call.summarized"],
    )
    with psycopg.connect(url) as conn:
        early = conn.execute(
            "SELECT event_types FROM webhook_subscriptions WHERE id = %s",
            (early_id,),
        ).fetchone()[0]
    assert early == ["call.summarized"]
    _run_alembic(empty_db, ["downgrade", "0082"])
    assert state() == (
        ["analyzed", "analyzing", "user_turn"],
        ["call.completed", "call.analyzed"],
    )


def test_0088_copies_and_syncs_the_hail_mail_prefixes(empty_db: str) -> None:
    """0088 adds local_prefix_workspace/local_prefix_name, copies the old
    columns into them, and keeps both pairs equal for old and new writers.
    The 0070 guard, which reads the old columns, still sees every head."""
    _run_alembic(empty_db, ["upgrade", "0087"])
    url = _to_libpq_url(to_sync_url(empty_db))
    org = "11111111-1111-1111-1111-111111111111"
    other = "22222222-2222-2222-2222-222222222222"
    third = "33333333-3333-3333-3333-333333333333"
    pairs = (
        "local_prefix_user, local_prefix_org, "
        "local_prefix_workspace, local_prefix_name"
    )
    insert = (
        "INSERT INTO email_domains (organization_id, kind, domain, "
        "verification_status, {cols}) VALUES (%s, 'hail_mail', %s, "
        "'verified', %s, %s) RETURNING id"
    )
    with psycopg.connect(url, autocommit=True) as conn:
        before = conn.execute(
            insert.format(cols="local_prefix_user, local_prefix_org"),
            (org, "acme+amber@mail.example.com", "acme", "amber"),
        ).fetchone()[0]
        stamped = conn.execute(
            "SELECT updated_at FROM email_domains WHERE id = %s", (before,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO retired_hail_mail_addresses "
            "(local_prefix_user, local_prefix_org, organization_id) "
            "VALUES ('globex', 'heron', %s)",
            (other,),
        )

    _run_alembic(empty_db, ["upgrade", "0088"])
    with psycopg.connect(url, autocommit=True) as conn:
        row = conn.execute(
            f"SELECT {pairs} FROM email_domains WHERE id = %s", (before,)
        ).fetchone()
        assert row == ("acme", "amber", "acme", "amber")
        # The copy is not an edit, and the updated_at trigger is back on.
        assert (
            conn.execute(
                "SELECT updated_at FROM email_domains WHERE id = %s", (before,)
            ).fetchone()[0]
            == stamped
        )
        trigger_enabled = conn.execute(
            "SELECT tgenabled FROM pg_trigger WHERE tgname = 'email_domains_updated_at'"
        ).fetchone()[0]
        assert trigger_enabled == "O"
        for index in (
            "email_domains_hail_mail_workspace_idx",
            "retired_hail_mail_addresses_workspace_idx",
        ):
            assert _index_def(conn, index) is not None, index
        retired = conn.execute(
            f"SELECT {pairs} FROM retired_hail_mail_addresses"
        ).fetchone()
        assert retired == ("globex", "heron", "globex", "heron")

        # An old writer (the website) sets only the old pair.
        conn.execute(
            "UPDATE email_domains SET local_prefix_org = 'heron' WHERE id = %s",
            (before,),
        )
        # A new writer sets only the new pair; the guard still refuses a
        # role name and a head another org retired.
        for head in ("admin", "globex"):
            with pytest.raises(psycopg.errors.IntegrityError):
                conn.execute(
                    insert.format(cols="local_prefix_workspace, local_prefix_name"),
                    (third, f"{head}+x@mail.example.com", head, "x"),
                )
        after = conn.execute(
            insert.format(cols="local_prefix_workspace, local_prefix_name"),
            (
                other,
                "initech+amber-heron-42@mail.example.com",
                "initech",
                "amber-heron-42",
            ),
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT {pairs} FROM email_domains WHERE id IN (%s, %s) ORDER BY 1",
            (before, after),
        ).fetchall()
        assert rows == [
            ("acme", "heron", "acme", "heron"),
            ("initech", "amber-heron-42", "initech", "amber-heron-42"),
        ]

    _run_alembic(empty_db, ["downgrade", "0087"])
    with psycopg.connect(url) as conn:
        assert _column_data_type(conn, "email_domains", "local_prefix_name") is None
        assert (
            _column_data_type(
                conn, "retired_hail_mail_addresses", "local_prefix_workspace"
            )
            is None
        )
        assert conn.execute(
            "SELECT local_prefix_user, local_prefix_org FROM email_domains "
            "WHERE id = %s",
            (before,),
        ).fetchone() == ("acme", "heron")
    _run_alembic(empty_db, ["upgrade", "head"])


def test_0090_drops_the_old_hail_mail_prefix_columns(empty_db: str) -> None:
    """0090 moves every hail-mail rule to local_prefix_workspace and
    local_prefix_name, drops the old pair, and downgrade brings it back."""
    _run_alembic(empty_db, ["upgrade", "0089"])
    url = _to_libpq_url(to_sync_url(empty_db))
    org = "11111111-1111-1111-1111-111111111111"
    other = "22222222-2222-2222-2222-222222222222"
    third = "33333333-3333-3333-3333-333333333333"
    insert = (
        "INSERT INTO email_domains (organization_id, kind, domain, "
        "verification_status, local_prefix_workspace, local_prefix_name) "
        "VALUES (%s, 'hail_mail', %s, 'verified', %s, %s) RETURNING id"
    )
    with psycopg.connect(url, autocommit=True) as conn:
        kept = conn.execute(
            insert, (org, "acme+amber@mail.example.com", "acme", "amber")
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO retired_hail_mail_addresses "
            "(local_prefix_workspace, local_prefix_name, organization_id) "
            "VALUES ('globex', 'heron', %s)",
            (other,),
        )

    # The upgrade stops when either part of either pair differs on a row.
    # All user triggers are off while a row is broken, so nothing else moves.
    for table, column, good, key, value in (
        ("email_domains", "local_prefix_user", "acme", "id", kept),
        ("email_domains", "local_prefix_org", "amber", "id", kept),
        (
            "retired_hail_mail_addresses",
            "local_prefix_user",
            "globex",
            "organization_id",
            other,
        ),
        (
            "retired_hail_mail_addresses",
            "local_prefix_org",
            "heron",
            "organization_id",
            other,
        ),
    ):
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
            conn.execute(
                f"UPDATE {table} SET {column} = 'other' WHERE {key} = %s", (value,)
            )
        with pytest.raises(RuntimeError, match="prefix columns differ"):
            _run_alembic(empty_db, ["upgrade", "0090"])
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(
                f"UPDATE {table} SET {column} = %s WHERE {key} = %s", (good, value)
            )
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")

    _run_alembic(empty_db, ["upgrade", "0090"])
    with psycopg.connect(url, autocommit=True) as conn:
        for table in ("email_domains", "retired_hail_mail_addresses"):
            for column in ("local_prefix_user", "local_prefix_org"):
                assert _column_data_type(conn, table, column) is None, (table, column)
        assert "local_prefix_workspace" in _index_def(
            conn, "email_domains_hail_mail_head_uq"
        )
        assert _index_def(conn, "email_domains_hail_mail_workspace_idx") is None
        assert _index_def(conn, "retired_hail_mail_addresses_workspace_idx") is None
        assert "local_prefix_workspace" in _constraint_src(
            conn, "retired_hail_mail_addresses_pkey"
        )
        assert "local_prefix_workspace" in _constraint_src(
            conn, "email_domains_prefix_kind_consistency"
        )
        reserved = _constraint_src(conn, "email_domains_workspace_prefix_not_reserved")
        assert reserved is not None and reserved.endswith("NOT VALID")
        assert _constraint_src(conn, "email_domains_user_prefix_not_reserved") is None
        assert (
            conn.execute(
                "SELECT count(*) FROM pg_proc "
                "WHERE proname = 'hail_mail_sync_prefix_columns'"
            ).fetchone()[0]
            == 0
        )

        # The rules hold on the new columns: a taken head, a role name, Hail's
        # own sender name and a head another org retired are all refused.
        for head in ("acme", "admin", "noreply", "globex"):
            with pytest.raises(psycopg.errors.IntegrityError):
                conn.execute(insert, (third, f"{head}+x@mail.example.com", head, "x"))
        # A head change retires the old address under the new columns.
        conn.execute(
            "UPDATE email_domains SET local_prefix_workspace = 'acme-new', "
            "domain = 'acme-new+amber@mail.example.com' WHERE id = %s",
            (kept,),
        )
        assert conn.execute(
            "SELECT local_prefix_workspace, local_prefix_name "
            "FROM retired_hail_mail_addresses WHERE organization_id = %s",
            (org,),
        ).fetchone() == ("acme", "amber")
        with pytest.raises(psycopg.errors.IntegrityError) as refused:
            conn.execute(insert, (third, "acme+x@mail.example.com", "acme", "x"))
        assert "workspace prefix" in str(refused.value)
        stamped_after_upgrade = conn.execute(
            "SELECT updated_at FROM email_domains WHERE id = %s", (kept,)
        ).fetchone()[0]

    _run_alembic(empty_db, ["downgrade", "0089"])
    with psycopg.connect(url, autocommit=True) as conn:
        assert conn.execute(
            "SELECT local_prefix_user, local_prefix_org, local_prefix_workspace, "
            "local_prefix_name FROM email_domains WHERE id = %s",
            (kept,),
        ).fetchone() == ("acme-new", "amber", "acme-new", "amber")
        # The copy is not an edit, and the updated_at trigger is back on.
        assert (
            conn.execute(
                "SELECT updated_at FROM email_domains WHERE id = %s", (kept,)
            ).fetchone()[0]
            == stamped_after_upgrade
        )
        assert (
            conn.execute(
                "SELECT tgenabled FROM pg_trigger "
                "WHERE tgname = 'email_domains_updated_at'"
            ).fetchone()[0]
            == "O"
        )
        retired = conn.execute(
            "SELECT local_prefix_user, local_prefix_org, local_prefix_workspace, "
            "local_prefix_name FROM retired_hail_mail_addresses ORDER BY 1"
        ).fetchall()
        assert retired == [
            ("acme", "amber", "acme", "amber"),
            ("globex", "heron", "globex", "heron"),
        ]
        assert "local_prefix_user" in _index_def(
            conn, "email_domains_hail_mail_head_uq"
        )
        assert _index_def(conn, "email_domains_hail_mail_workspace_idx") is not None
        assert "local_prefix_user" in _constraint_src(
            conn, "retired_hail_mail_addresses_pkey"
        )
        # The sync trigger is back: an old writer fills the new pair.
        conn.execute(
            "UPDATE email_domains SET local_prefix_org = 'heron' WHERE id = %s",
            (kept,),
        )
        assert conn.execute(
            "SELECT local_prefix_name FROM email_domains WHERE id = %s", (kept,)
        ).fetchone() == ("heron",)
    _run_alembic(empty_db, ["upgrade", "head"])


def test_0104_makes_the_hail_mail_name_optional(empty_db: str) -> None:
    """0104 lets a hail-mail row have no name prefix (a bare address), and
    downgrade stops while such a row exists."""
    _run_alembic(empty_db, ["upgrade", "0103"])
    url = _to_libpq_url(to_sync_url(empty_db))
    org = "11111111-1111-1111-1111-111111111111"
    other = "22222222-2222-2222-2222-222222222222"
    insert = (
        "INSERT INTO email_domains (organization_id, kind, domain, "
        "verification_status, local_prefix_workspace, local_prefix_name) "
        "VALUES (%s, 'hail_mail', %s, 'verified', %s, %s) RETURNING id"
    )
    with psycopg.connect(url, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, (org, "acme@mail.example.com", "acme", None))
        kept = conn.execute(
            insert, (org, "acme+amber@mail.example.com", "acme", "amber")
        ).fetchone()[0]

    _run_alembic(empty_db, ["upgrade", "0104"])
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "UPDATE email_domains SET local_prefix_name = NULL, "
            "domain = 'acme@mail.example.com' WHERE id = %s",
            (kept,),
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, (other, "globex+@mail.example.com", "globex", ""))
        # Releasing a bare address records an empty name.
        conn.execute("DELETE FROM email_domains WHERE id = %s", (kept,))
        assert conn.execute(
            "SELECT local_prefix_workspace, local_prefix_name "
            "FROM retired_hail_mail_addresses"
        ).fetchall() == [("acme", "")]
        with pytest.raises(psycopg.errors.IntegrityError) as refused:
            conn.execute(insert, (other, "acme@mail.example.com", "acme", None))
        assert "workspace prefix acme is retired" in str(refused.value)
        bare = conn.execute(
            insert, (org, "acme@mail.example.com", "acme", None)
        ).fetchone()[0]

    with pytest.raises(RuntimeError, match="without a name prefix"):
        _run_alembic(empty_db, ["downgrade", "0103"])
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "UPDATE email_domains SET local_prefix_name = 'amber', "
            "domain = 'acme+amber@mail.example.com' WHERE id = %s",
            (bare,),
        )
    _run_alembic(empty_db, ["downgrade", "0103"])
    with psycopg.connect(url, autocommit=True) as conn:
        assert "local_prefix_name IS NOT NULL" in _constraint_src(
            conn, "email_domains_prefix_kind_consistency"
        )
    _run_alembic(empty_db, ["upgrade", "head"])


def test_0109_welcome_calls_one_per_user_and_phone(empty_db: str) -> None:
    """0109: one welcome call per user and per phone, the model's statuses
    and attempt bound, and a deleted call leaves the row."""
    from hailhq.core.welcome_calls import MAX_ATTEMPTS, STATUSES

    _run_alembic(empty_db, ["upgrade", "0109"])
    url = _to_libpq_url(to_sync_url(empty_db))
    insert = (
        "INSERT INTO welcome_calls (user_id, organization_id, phone_e164, "
        "first_name, workspace_name, email, due_at, status, attempts) "
        "VALUES (gen_random_uuid(), gen_random_uuid(), %s, 'Sam', 'Northgate', "
        "'sam@example.com', now(), %s, %s) RETURNING id, user_id"
    )
    with psycopg.connect(url, autocommit=True) as conn:
        for n, status in enumerate(STATUSES):
            conn.execute(insert, (f"+1415555{n:04d}", status, 0))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(insert, ("+14155550000", "scheduled", 0))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, ("+14155550100", "done", 0))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, ("+14155550101", "scheduled", MAX_ATTEMPTS + 1))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, ("4155550102", "scheduled", 0))
        row_id, user_id = conn.execute(
            insert, ("+14155550103", "scheduled", MAX_ATTEMPTS)
        ).fetchone()
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO welcome_calls (user_id, organization_id, phone_e164, "
                "first_name, workspace_name, email, due_at) VALUES (%s, "
                "gen_random_uuid(), '+14155550104', 'Sam', 'N', 's@example.com', "
                "now())",
                (user_id,),
            )
        call_id = conn.execute(
            "INSERT INTO calls (organization_id, voice_config, transport) "
            "VALUES (gen_random_uuid(), '{}', 'browser') RETURNING id"
        ).fetchone()[0]
        conn.execute(
            "UPDATE welcome_calls SET last_call_id = %s WHERE id = %s",
            (call_id, row_id),
        )
        conn.execute("DELETE FROM calls WHERE id = %s", (call_id,))
        assert conn.execute(
            "SELECT last_call_id FROM welcome_calls WHERE id = %s", (row_id,)
        ).fetchone() == (None,)
    _run_alembic(empty_db, ["downgrade", "0105"])
    with psycopg.connect(url, autocommit=True) as conn:
        assert not _table_exists(conn, "welcome_calls")
    _run_alembic(empty_db, ["upgrade", "head"])


def test_0123_welcome_call_samples_have_their_own_keys(empty_db: str) -> None:
    """0123: sample rows next to welcome rows. Each kind is one per user and
    per phone, a sample also one per workspace; a welcome row holds no
    sample columns; the step and status CHECKs hold."""
    from hailhq.core.welcome_calls import KINDS, MESSAGE_STATUSES, STEPS

    assert KINDS == ("welcome", "sample")
    assert STEPS == ("agent", "passed", "caller")
    assert MESSAGE_STATUSES == ("scheduled", "sending", "sent", "skipped", "failed")
    _run_alembic(empty_db, ["upgrade", "0123"])
    url = _to_libpq_url(to_sync_url(empty_db))
    insert = (
        "INSERT INTO welcome_calls (user_id, organization_id, phone_e164, "
        "first_name, workspace_name, email, due_at, kind, steps, text_status) "
        "VALUES (%s, %s, %s, 'Sam', 'Northgate', 'sam@example.com', now(), %s, "
        "%s, %s) RETURNING id"
    )
    user, org = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(insert, (user, org, "+14155550100", "welcome", [], None))
        # The same person and phone get a sample too.
        conn.execute(
            insert, (user, org, "+14155550100", "sample", ["agent"], "scheduled")
        )
        for other_user, other_org, phone in (
            (user, uuid.uuid4(), "+14155550101"),
            (uuid.uuid4(), uuid.uuid4(), "+14155550100"),
            (uuid.uuid4(), org, "+14155550102"),
        ):
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (other_user, other_org, phone, "sample", [], None))
        for kind, steps, text_status in (
            ("other", [], None),
            ("sample", ["ring"], None),
            ("sample", ["agent", "passed", "caller"], None),
            ("sample", [], "done"),
            ("welcome", ["agent"], None),
            ("welcome", [], "scheduled"),
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    insert,
                    (
                        uuid.uuid4(),
                        uuid.uuid4(),
                        "+14155550199",
                        kind,
                        steps,
                        text_status,
                    ),
                )
        # A text consent keeps its version and its time together, and only
        # on a test run.
        consent = (
            "INSERT INTO welcome_calls (user_id, organization_id, phone_e164, "
            "first_name, workspace_name, email, due_at, kind, "
            "text_consent_version, text_consent_at) VALUES (gen_random_uuid(), "
            "gen_random_uuid(), %s, 'Sam', 'N', 's@example.com', now(), %s, %s, %s)"
        )
        conn.execute(consent, ("+14155550103", "sample", "v1", datetime.now(UTC)))
        for kind, version, at in (
            ("sample", "v1", None),
            ("sample", None, datetime.now(UTC)),
            ("welcome", "v1", datetime.now(UTC)),
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(consent, ("+14155550104", kind, version, at))
        conn.execute("DELETE FROM welcome_calls WHERE phone_e164 = '+14155550103'")
    _run_alembic(empty_db, ["downgrade", "0122"])
    with psycopg.connect(url, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM welcome_calls").fetchone() == (1,)
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO welcome_calls (user_id, organization_id, phone_e164, "
                "first_name, workspace_name, email, due_at) VALUES (gen_random_uuid(),"
                " gen_random_uuid(), '+14155550100', 'Sam', 'N', 's@example.com', "
                "now())"
            )
    _run_alembic(empty_db, ["upgrade", "head"])


def test_forward_queue_poll_index_exists(empty_db: str) -> None:
    """After 0010 a partial index covers the forward worker's 1s poll
    (status='queued' AND direction='outbound') so it never seq-scans
    emails."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        indexdef = _index_def(conn, "emails_forward_queue_idx")
        assert indexdef is not None, "partial index emails_forward_queue_idx missing"
        assert "WHERE" in indexdef
        assert "queued" in indexdef
        assert "outbound" in indexdef
        assert "created_at" in indexdef


def test_inbound_provider_message_id_dedupe_index_exists(empty_db: str) -> None:
    """After 0016 the old org-scoped inbound pmid index is replaced by two
    kind-aware partial unique indexes: one for hail_mail (org-scoped) and one
    for custom (domain-scoped)."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        # Old global index must be gone.
        assert (
            _index_def(conn, "emails_inbound_provider_message_id_uq") is None
        ), "old emails_inbound_provider_message_id_uq still present after 0016"

        # hail_mail: org-scoped, partial on hail_mail kind.
        hm_pmid = _index_def(conn, "emails_hailmail_inbound_pmid_uq")
        assert hm_pmid is not None, "emails_hailmail_inbound_pmid_uq missing"
        assert "UNIQUE" in hm_pmid
        assert "organization_id" in hm_pmid
        assert "provider_message_id" in hm_pmid
        assert "inbound" in hm_pmid
        assert "hail_mail" in hm_pmid

        # custom: domain-scoped, partial on custom kind.
        cu_pmid = _index_def(conn, "emails_custom_inbound_pmid_uq")
        assert cu_pmid is not None, "emails_custom_inbound_pmid_uq missing"
        assert "UNIQUE" in cu_pmid
        assert "email_domain_id" in cu_pmid
        assert "provider_message_id" in cu_pmid
        assert "inbound" in cu_pmid
        assert "custom" in cu_pmid

        # hail_mail message_id index: org-scoped.
        hm_mid = _index_def(conn, "emails_hailmail_inbound_message_id_uq")
        assert hm_mid is not None, "emails_hailmail_inbound_message_id_uq missing"
        assert "UNIQUE" in hm_mid
        assert "organization_id" in hm_mid
        assert "message_id" in hm_mid
        assert "hail_mail" in hm_mid

        # custom message_id index: domain-scoped.
        cu_mid = _index_def(conn, "emails_custom_inbound_message_id_uq")
        assert cu_mid is not None, "emails_custom_inbound_message_id_uq missing"
        assert "UNIQUE" in cu_mid
        assert "email_domain_id" in cu_mid
        assert "message_id" in cu_mid
        assert "custom" in cu_mid

        # Old message_id index must also be gone.
        assert (
            _index_def(conn, "emails_inbound_message_id_uq") is None
        ), "old emails_inbound_message_id_uq still present after 0016"


def test_audit_log_idempotent_on_already_converted_column(empty_db: str) -> None:
    """The original case migration 0004 was designed for: fresh DB after
    deb3692 where call_end_reason landed at 0003 and the audit_log
    conversion was silently dropped. 0004's audit_log guard must still
    convert the column even when call_end_reason already exists.

    This is a regression test for the original 0004 design — left in
    place so a future cleanup doesn't accidentally tighten the guard
    to "audit_log AND no call_end_reason".
    """
    _run_alembic(empty_db, ["upgrade", "0003"])

    # 0003 only touches call_end_reason; audit_log.api_key_id is still
    # TEXT at this point (no migration has converted it yet).
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_data_type(conn, "audit_log", "api_key_id") == "text"
        assert _enum_exists(conn, "call_end_reason")

    _run_alembic(empty_db, ["upgrade", "head"])
    _assert_head_schema(empty_db)


def test_head_schema_forbids_email_inbound(empty_db: str) -> None:
    """email_inbound was collapsed into the single ``email`` channel. At head,
    neither channel CHECK may permit it — the value must be gone from the
    schema, not merely unused."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        for name in ("usage_events_channel_check", "account_credits_channel_check"):
            src = _constraint_src(conn, name)
            assert src is not None, f"{name} missing"
            assert (
                "email_inbound" not in src
            ), f"{name} still permits email_inbound: {src}"


def test_email_inbound_rows_converted_on_upgrade(empty_db: str) -> None:
    """A DB that ran 0011 while the channel was live may hold email_inbound
    rows. 0012 must convert them to email *before* narrowing the CHECK — else
    Postgres validates the narrower constraint against the leftover row and
    aborts, re-breaking the deploy."""
    _run_alembic(empty_db, ["upgrade", "0011"])
    org = "11111111-1111-1111-1111-111111111111"
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db)), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO usage_events (organization_id, channel, units) "
            "VALUES (%s, 'email_inbound', 1)",
            (org,),
        )
        conn.execute(
            "INSERT INTO account_credits "
            "(organization_id, kind, channel, amount_cents, source) "
            "VALUES (%s, 'debit', 'email_inbound', -1, 'test')",
            (org,),
        )

    _run_alembic(empty_db, ["upgrade", "head"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        for table in ("usage_events", "account_credits"):
            remaining = conn.execute(
                f"SELECT count(*) FROM {table} WHERE channel = 'email_inbound'"
            ).fetchone()[0]
            assert remaining == 0, f"{table} still has email_inbound rows"
        converted = conn.execute(
            "SELECT count(*) FROM usage_events WHERE channel = 'email'"
        ).fetchone()[0]
        assert (
            converted == 1
        ), "the email_inbound usage_event was not converted to email"


def test_0013_drops_per_domain_webhook(empty_db: str) -> None:
    """0013 removes webhook_url and webhook_secret_encrypted from email_domains,
    re-expresses email_domains_inbound_action without webhook_url, drops
    email_domains_webhook_pair, and tightens webhook_deliveries_target_check
    to require subscription_id. A full down/up round-trip must also succeed."""
    # Apply migrations 0001..0013 (pinned: 0014 drops target_check entirely).
    _run_alembic(empty_db, ["upgrade", "0013"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        # Primary assertion: the two webhook columns are gone.
        assert (
            _column_data_type(conn, "email_domains", "webhook_url") is None
        ), "email_domains.webhook_url still present after 0013"
        assert (
            _column_data_type(conn, "email_domains", "webhook_secret_encrypted") is None
        ), "email_domains.webhook_secret_encrypted still present after 0013"
        # The paired constraint should be gone too.
        assert not _constraint_exists(
            conn, "email_domains_webhook_pair"
        ), "email_domains_webhook_pair constraint still present after 0013"
        # The inbound-action CHECK must no longer mention webhook_url.
        src = _constraint_src(conn, "email_domains_inbound_action")
        assert src is not None, "email_domains_inbound_action constraint missing"
        assert (
            "webhook_url" not in src
        ), f"email_domains_inbound_action still references webhook_url: {src}"
        # Deliveries target CHECK should only require subscription_id.
        delivery_src = _constraint_src(conn, "webhook_deliveries_target_check")
        assert delivery_src is not None, "webhook_deliveries_target_check missing"
        assert (
            "email_domain_id" not in delivery_src
        ), f"webhook_deliveries_target_check still references email_domain_id: {delivery_src}"

    # Round-trip: downgrade one step, then upgrade back to head.
    _run_alembic(empty_db, ["downgrade", "-1"])
    _run_alembic(empty_db, ["upgrade", "head"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        # After round-trip, columns are still absent.
        assert (
            _column_data_type(conn, "email_domains", "webhook_url") is None
        ), "email_domains.webhook_url reappeared after round-trip upgrade"
        assert (
            _column_data_type(conn, "email_domains", "webhook_secret_encrypted") is None
        ), "email_domains.webhook_secret_encrypted reappeared after round-trip upgrade"


def _column_is_nullable(conn: psycopg.Connection, table: str, column: str) -> bool:
    cur = conn.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = %s AND column_name = %s",
        (table, column),
    )
    row = cur.fetchone()
    assert row is not None, f"{table}.{column} missing"
    return row[0] == "YES"


def _fk_delete_rule(conn: psycopg.Connection, conname: str) -> str | None:
    """Return the FK ON DELETE action: 'c' cascade, 'n' set null, 'a' no action."""
    cur = conn.execute(
        "SELECT confdeltype FROM pg_constraint WHERE conname = %s", (conname,)
    )
    row = cur.fetchone()
    return row[0] if row else None


def _column_exists(conn: psycopg.Connection, table: str, column: str) -> bool:
    return _column_data_type(conn, table, column) is not None


def test_0014_tightens_webhook_delivery_ownership(empty_db: str) -> None:
    """0014 makes webhook_deliveries.subscription_id NOT NULL, drops the
    degenerate webhook_deliveries_target_check, and switches the
    email_domain_id FK from ON DELETE CASCADE to SET NULL. A down/up
    round-trip must restore the 0013 state and re-tighten cleanly.

    Pinned to explicit revisions so this test is independent of head."""
    _run_alembic(empty_db, ["upgrade", "0014"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert not _column_is_nullable(
            conn, "webhook_deliveries", "subscription_id"
        ), "subscription_id should be NOT NULL after 0014"
        assert not _constraint_exists(
            conn, "webhook_deliveries_target_check"
        ), "degenerate target CHECK should be dropped by 0014"
        assert (
            _fk_delete_rule(conn, "webhook_deliveries_email_domain_id_fkey") == "n"
        ), "email_domain_id FK should be ON DELETE SET NULL after 0014"

    # Round-trip: downgrade to 0013 (restores the looser schema), then back.
    _run_alembic(empty_db, ["downgrade", "0013"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_is_nullable(
            conn, "webhook_deliveries", "subscription_id"
        ), "subscription_id should be nullable again at 0013"
        assert _constraint_exists(
            conn, "webhook_deliveries_target_check"
        ), "target CHECK should be restored at 0013"
        assert (
            _fk_delete_rule(conn, "webhook_deliveries_email_domain_id_fkey") == "c"
        ), "email_domain_id FK should be CASCADE again at 0013"

    _run_alembic(empty_db, ["upgrade", "0014"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert not _column_is_nullable(
            conn, "webhook_deliveries", "subscription_id"
        ), "subscription_id should be NOT NULL again after round-trip"
        assert (
            _fk_delete_rule(conn, "webhook_deliveries_email_domain_id_fkey") == "n"
        ), "email_domain_id FK should be SET NULL again after round-trip"


def test_0015_email_domain_dns_records(empty_db: str) -> None:
    """0015 renames email_domains.dkim_records -> dns_records and adds a
    nullable mail_from_status column. A down/up round-trip must restore the
    0014 state (dkim_records back, dns_records/mail_from_status gone) and
    re-apply cleanly."""
    _run_alembic(empty_db, ["upgrade", "0015"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_exists(
            conn, "email_domains", "dns_records"
        ), "email_domains.dns_records missing after 0015"
        assert not _column_exists(
            conn, "email_domains", "dkim_records"
        ), "email_domains.dkim_records still present after 0015"
        assert _column_exists(
            conn, "email_domains", "mail_from_status"
        ), "email_domains.mail_from_status missing after 0015"
        assert _column_is_nullable(
            conn, "email_domains", "mail_from_status"
        ), "email_domains.mail_from_status should be nullable after 0015"

    # Round-trip: downgrade to 0014 — old column name back, new ones gone.
    _run_alembic(empty_db, ["downgrade", "0014"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_exists(
            conn, "email_domains", "dkim_records"
        ), "email_domains.dkim_records should be restored at 0014"
        assert not _column_exists(
            conn, "email_domains", "dns_records"
        ), "email_domains.dns_records should be gone at 0014"
        assert not _column_exists(
            conn, "email_domains", "mail_from_status"
        ), "email_domains.mail_from_status should be gone at 0014"

    # Re-upgrade to confirm the migration applies cleanly a second time.
    _run_alembic(empty_db, ["upgrade", "0015"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_exists(
            conn, "email_domains", "dns_records"
        ), "email_domains.dns_records missing after round-trip upgrade"
        assert not _column_exists(
            conn, "email_domains", "dkim_records"
        ), "email_domains.dkim_records reappeared after round-trip upgrade"
        assert _column_exists(
            conn, "email_domains", "mail_from_status"
        ), "email_domains.mail_from_status missing after round-trip upgrade"


def test_0016_custom_domain_inbound_dedup(empty_db: str) -> None:
    """0016 adds email_domain_kind column, drops two old org-scoped inbound
    dedup indexes, and creates four kind-aware replacement partial unique indexes.
    A down/up round-trip must restore the 0015 state (two old indexes back,
    email_domain_kind gone) and re-apply cleanly."""
    _run_alembic(empty_db, ["upgrade", "0016"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        # email_domain_kind column must exist after 0016.
        assert _column_exists(
            conn, "emails", "email_domain_kind"
        ), "emails.email_domain_kind missing after 0016"

        # Four new kind-aware partial unique indexes must exist.
        assert (
            _index_def(conn, "emails_hailmail_inbound_message_id_uq") is not None
        ), "emails_hailmail_inbound_message_id_uq missing after 0016"
        assert (
            _index_def(conn, "emails_custom_inbound_message_id_uq") is not None
        ), "emails_custom_inbound_message_id_uq missing after 0016"
        assert (
            _index_def(conn, "emails_hailmail_inbound_pmid_uq") is not None
        ), "emails_hailmail_inbound_pmid_uq missing after 0016"
        assert (
            _index_def(conn, "emails_custom_inbound_pmid_uq") is not None
        ), "emails_custom_inbound_pmid_uq missing after 0016"

        # The two old org-scoped indexes must be gone.
        assert (
            _index_def(conn, "emails_inbound_message_id_uq") is None
        ), "emails_inbound_message_id_uq still present after 0016"
        assert (
            _index_def(conn, "emails_inbound_provider_message_id_uq") is None
        ), "emails_inbound_provider_message_id_uq still present after 0016"

    # Round-trip: downgrade to 0015 — old indexes back, new column gone.
    _run_alembic(empty_db, ["downgrade", "0015"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert not _column_exists(
            conn, "emails", "email_domain_kind"
        ), "emails.email_domain_kind should be gone at 0015"

        # Old org-scoped indexes restored.
        assert (
            _index_def(conn, "emails_inbound_message_id_uq") is not None
        ), "emails_inbound_message_id_uq should be restored at 0015"
        assert (
            _index_def(conn, "emails_inbound_provider_message_id_uq") is not None
        ), "emails_inbound_provider_message_id_uq should be restored at 0015"

        # Four new indexes gone.
        assert (
            _index_def(conn, "emails_hailmail_inbound_message_id_uq") is None
        ), "emails_hailmail_inbound_message_id_uq should be gone at 0015"
        assert (
            _index_def(conn, "emails_custom_inbound_message_id_uq") is None
        ), "emails_custom_inbound_message_id_uq should be gone at 0015"
        assert (
            _index_def(conn, "emails_hailmail_inbound_pmid_uq") is None
        ), "emails_hailmail_inbound_pmid_uq should be gone at 0015"
        assert (
            _index_def(conn, "emails_custom_inbound_pmid_uq") is None
        ), "emails_custom_inbound_pmid_uq should be gone at 0015"

    # Re-upgrade to confirm 0016 applies cleanly a second time.
    _run_alembic(empty_db, ["upgrade", "0016"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _column_exists(
            conn, "emails", "email_domain_kind"
        ), "emails.email_domain_kind missing after round-trip upgrade"
        assert (
            _index_def(conn, "emails_hailmail_inbound_message_id_uq") is not None
        ), "emails_hailmail_inbound_message_id_uq missing after round-trip upgrade"
        assert (
            _index_def(conn, "emails_custom_inbound_pmid_uq") is not None
        ), "emails_custom_inbound_pmid_uq missing after round-trip upgrade"


def test_0017_custom_domain_global_unique(empty_db: str) -> None:
    """0017 adds a partial unique index on email_domains.domain filtered to
    kind='custom', enforcing one custom row per domain across all orgs.
    A down/up round-trip must restore the 0016 state (index absent) and
    re-apply cleanly."""
    _run_alembic(empty_db, ["upgrade", "0017"])

    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        indexdef = _index_def(conn, "email_domains_custom_domain_global_uq")
        assert (
            indexdef is not None
        ), "email_domains_custom_domain_global_uq missing after 0017"
        assert "UNIQUE" in indexdef, "index is not unique"
        assert "domain" in indexdef, "index does not cover domain column"
        assert "custom" in indexdef, "index WHERE clause missing kind='custom' filter"

    # Downgrade to 0016 — the index must be gone.
    _run_alembic(empty_db, ["downgrade", "0016"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert (
            _index_def(conn, "email_domains_custom_domain_global_uq") is None
        ), "email_domains_custom_domain_global_uq should be gone at 0016"

    # Re-upgrade to 0017 — must apply cleanly a second time.
    _run_alembic(empty_db, ["upgrade", "0017"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        indexdef = _index_def(conn, "email_domains_custom_domain_global_uq")
        assert (
            indexdef is not None
        ), "email_domains_custom_domain_global_uq missing after round-trip upgrade"
        assert "UNIQUE" in indexdef
        assert "custom" in indexdef


def test_0041_e164_unique_is_partial(empty_db: str) -> None:
    """After 0041 the full UNIQUE on phone_numbers.e164 is replaced by a
    partial unique index excluding released tombstones — so a number Twilio
    recycles can be re-acquired while the released row stays for billing
    history."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert not _constraint_exists(
            conn, "phone_numbers_e164_key"
        ), "full unique on phone_numbers.e164 still present after 0041"
        indexdef = _index_def(conn, "phone_numbers_e164_live_uniq")
        assert (
            indexdef is not None
        ), "partial unique index phone_numbers_e164_live_uniq missing"
        assert "UNIQUE" in indexdef
        assert "released" in indexdef, "index WHERE clause missing released filter"


def test_0054_handover_members(empty_db: str) -> None:
    """0054 lets a handover row point at a contact OR an org member (no FK
    to the website-owned users table). Existing contact rows survive and get
    a surrogate id; downgrade drops member rows and restores the old PK."""
    import uuid

    _run_alembic(empty_db, ["upgrade", "0053"])
    org, agent, contact, user = (uuid.uuid4() for _ in range(4))
    url = _to_libpq_url(to_sync_url(empty_db))
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO agents (id, organization_id, name, system_prompt) "
            "VALUES (%s, %s, 'Desk', 'Help.')",
            (agent, org),
        )
        conn.execute(
            "INSERT INTO contacts (id, organization_id, name, phone_e164) "
            "VALUES (%s, %s, 'Sam', '+14155550100')",
            (contact, org),
        )
        conn.execute(
            "INSERT INTO agent_handover_contacts "
            "(agent_id, contact_id, note, position) VALUES (%s, %s, 'x', 0)",
            (agent, contact),
        )

    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(url, autocommit=True) as conn:
        row = conn.execute(
            "SELECT id, contact_id, user_id FROM agent_handover_contacts"
        ).fetchone()
        assert row[0] is not None and row[1] == contact and row[2] is None
        conn.execute(
            "INSERT INTO agent_handover_contacts "
            "(agent_id, user_id, note, position) VALUES (%s, %s, 'y', 1)",
            (agent, user),
        )
        ins = "INSERT INTO agent_handover_contacts "
        for sql, args in (
            # neither set
            (
                ins + "(agent_id, note, position) VALUES (%s, 'z', 2)",
                (agent,),
            ),
            # duplicate member
            (
                ins + "(agent_id, user_id, note, position) VALUES (%s, %s, 'z', 2)",
                (agent, user),
            ),
            # duplicate contact
            (
                ins + "(agent_id, contact_id, note, position) VALUES (%s, %s, 'z', 2)",
                (agent, contact),
            ),
        ):
            with pytest.raises(psycopg.errors.IntegrityError):
                conn.execute(sql, args)

    _run_alembic(empty_db, ["downgrade", "0053"])
    with psycopg.connect(url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT agent_id, contact_id FROM agent_handover_contacts"
        ).fetchall()
        assert rows == [(agent, contact)]
        assert _column_data_type(conn, "agent_handover_contacts", "user_id") is None
        assert _constraint_exists(conn, "agent_handover_contacts_pkey")


def test_0094_knowledge_tables(empty_db: str) -> None:
    """0094 installs pgvector and the knowledge tables, and widens the
    upload purposes."""
    _run_alembic(empty_db, ["upgrade", "head"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert _table_exists(conn, "knowledge_documents")
        assert _table_exists(conn, "knowledge_pieces")
        assert _table_exists(conn, "organization_knowledge")
        embedding = conn.execute(
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = 'knowledge_pieces'::regclass AND attname = 'embedding'"
        ).fetchone()
        assert embedding is not None and embedding[0] == "halfvec(1536)"
        method = conn.execute(
            "SELECT am.amname FROM pg_class c JOIN pg_am am ON am.oid = c.relam "
            "WHERE c.relname = 'knowledge_pieces_embedding_idx'"
        ).fetchone()
        assert method == ("hnsw",)
        assert _constraint_exists(conn, "knowledge_pieces_embedding_check")
        assert "knowledge_document" in (
            _constraint_src(conn, "file_uploads_purpose_check") or ""
        )
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db)), autocommit=True) as conn:
        # An unused texting evidence link must survive the downgrade.
        conn.execute(
            "INSERT INTO file_uploads (organization_id, purpose, filename, "
            "content_type, s3_key) VALUES (gen_random_uuid(), 'sms_evidence', "
            "'consent.png', 'image/png', 'sms-evidence/x')"
        )
    _run_alembic(empty_db, ["downgrade", "0093"])
    with psycopg.connect(_to_libpq_url(to_sync_url(empty_db))) as conn:
        assert not _table_exists(conn, "knowledge_pieces")
        assert "sms_evidence" in (
            _constraint_src(conn, "file_uploads_purpose_check") or ""
        )
        kept = conn.execute(
            "SELECT count(*) FROM file_uploads WHERE purpose = 'sms_evidence'"
        ).fetchone()
        assert kept == (1,)
        assert "knowledge_document" not in (
            _constraint_src(conn, "file_uploads_purpose_check") or ""
        )


def test_0094_uses_an_extensions_schema(empty_db: str) -> None:
    """Supabase keeps extensions in an ``extensions`` schema on the search
    path: 0094 installs pgvector there and its tables still work."""
    url = _to_libpq_url(to_sync_url(empty_db))
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP EXTENSION IF EXISTS vector CASCADE")
        conn.execute("CREATE SCHEMA extensions")
        database = conn.execute("SELECT current_database()").fetchone()[0]
        conn.execute(
            f'ALTER DATABASE "{database}" SET search_path = "$user", public, extensions'
        )
    try:
        _run_alembic(empty_db, ["upgrade", "head"])
        with psycopg.connect(url) as conn:
            schema = conn.execute(
                "SELECT extnamespace::regnamespace::text FROM pg_extension "
                "WHERE extname = 'vector'"
            ).fetchone()
            assert schema == ("extensions",)
            conn.execute("SELECT '[1,2]'::halfvec <=> '[2,1]'::halfvec").fetchone()
            method = conn.execute(
                "SELECT am.amname FROM pg_class c JOIN pg_am am ON am.oid = c.relam "
                "WHERE c.relname = 'knowledge_pieces_embedding_idx'"
            ).fetchone()
            assert method == ("hnsw",)
    finally:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f'ALTER DATABASE "{database}" RESET search_path')
            conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
            conn.execute("CREATE SCHEMA public")
            conn.execute("GRANT ALL ON SCHEMA public TO public")
            conn.execute("DROP EXTENSION IF EXISTS vector CASCADE")
            conn.execute("DROP SCHEMA IF EXISTS extensions CASCADE")


def test_0102_lets_a_document_hold_several_values_of_one_tag_type(
    empty_db: str,
) -> None:
    """0102 keys document tags on a new id: existing value and cleared rows
    stay, a type can hold several values (each once), and at most one
    cleared row. Downgrade keeps one row per type."""
    _run_alembic(empty_db, ["upgrade", "0101"])
    url = _to_libpq_url(to_sync_url(empty_db))
    org = "11111111-1111-1111-1111-111111111111"
    with psycopg.connect(url, autocommit=True) as conn:
        upload = conn.execute(
            "INSERT INTO file_uploads (organization_id, purpose, filename, "
            "content_type, s3_key) VALUES (%s, 'knowledge_document', 'a.md', "
            "'text/markdown', 'k') RETURNING id",
            (org,),
        ).fetchone()[0]
        doc = conn.execute(
            "INSERT INTO knowledge_documents (organization_id, file_upload_id, "
            "name, content_type, size_bytes) VALUES (%s, %s, 'a.md', "
            "'text/markdown', 1) RETURNING id",
            (org, upload),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO knowledge_tag_values VALUES "
            "(%s, 'brand', 'northgate solar', 'Northgate Solar')",
            (org,),
        )
        conn.execute(
            "INSERT INTO knowledge_document_tags VALUES "
            "(%s, %s, 'brand', 'northgate solar', false), "
            "(%s, %s, 'serial_id', NULL, true)",
            (org, doc, org, doc),
        )

    _run_alembic(empty_db, ["upgrade", "0102"])
    with psycopg.connect(url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT id IS NOT NULL, type, value_key, is_manual "
            "FROM knowledge_document_tags ORDER BY type"
        ).fetchall()
        assert rows == [
            (True, "brand", "northgate solar", False),
            (True, "serial_id", None, True),
        ]
        conn.execute(
            "INSERT INTO knowledge_tag_values VALUES (%s, 'brand', 'ardent', 'Ardent')",
            (org,),
        )
        conn.execute(
            "INSERT INTO knowledge_document_tags "
            "(organization_id, document_id, type, value_key, is_manual) "
            "VALUES (%s, %s, 'brand', 'ardent', false)",
            (org, doc),
        )
        insert = (
            "INSERT INTO knowledge_document_tags "
            "(organization_id, document_id, type, value_key, is_manual) "
            "VALUES (%s, %s, %s, %s, true)"
        )
        # A value once per type; one cleared row per type.
        for tag_type, value_key in (("brand", "ardent"), ("serial_id", None)):
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (org, doc, tag_type, value_key))

    _run_alembic(empty_db, ["downgrade", "0101"])
    with psycopg.connect(url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT type, value_key FROM knowledge_document_tags ORDER BY type"
        ).fetchall()
        # Serial ID tags go: the old schema knew only brands.
        assert rows == [("brand", "ardent")]
        values = conn.execute("SELECT value_key FROM knowledge_tag_values").fetchall()
        assert values == [("ardent",)]


def test_0102_saves_existing_brands_again_with_single_spaces(empty_db: str) -> None:
    """A brand saved the old way with a run of spaces, or a non-breaking
    space, gets the key the API uses now. Two spellings that now share a key
    become one value, and every document points at it."""
    from hailhq.core.knowledge.tags import check_tag_value, tag_key

    _run_alembic(empty_db, ["upgrade", "0101"])
    url = _to_libpq_url(to_sync_url(empty_db))
    org = "11111111-1111-1111-1111-111111111111"
    with psycopg.connect(url, autocommit=True) as conn:
        docs = []
        for name in ("a.md", "b.md", "c.md"):
            upload = conn.execute(
                "INSERT INTO file_uploads (organization_id, purpose, filename, "
                "content_type, s3_key) VALUES (%s, 'knowledge_document', %s, "
                "'text/markdown', %s) RETURNING id",
                (org, name, name),
            ).fetchone()[0]
            docs.append(
                conn.execute(
                    "INSERT INTO knowledge_documents (organization_id, "
                    "file_upload_id, name, content_type, size_bytes) VALUES "
                    "(%s, %s, %s, 'text/markdown', 1) RETURNING id",
                    (org, upload, name),
                ).fetchone()[0]
            )
        for key, value in (
            ("northgate solar", "Northgate Solar"),
            ("northgate  solar", "Northgate  Solar"),
            ("ardent\u00a0co", "Ardent\u00a0Co"),
        ):
            conn.execute(
                "INSERT INTO knowledge_tag_values VALUES (%s, 'brand', %s, %s)",
                (org, key, value),
            )
        for doc, key, manual in (
            (docs[0], "northgate solar", True),
            (docs[1], "northgate  solar", False),
            (docs[2], "ardent\u00a0co", False),
        ):
            conn.execute(
                "INSERT INTO knowledge_document_tags VALUES (%s, %s, 'brand', %s, %s)",
                (org, doc, key, manual),
            )

    _run_alembic(empty_db, ["upgrade", "0102"])
    with psycopg.connect(url, autocommit=True) as conn:
        values = conn.execute(
            "SELECT value_key, value FROM knowledge_tag_values ORDER BY value_key"
        ).fetchall()
        assert values == [
            ("ardent co", "Ardent Co"),
            ("northgate solar", "Northgate Solar"),
        ]
        for key, value in values:
            assert tag_key("brand", check_tag_value("brand", value)) == key
        tags = conn.execute(
            "SELECT document_id, value_key, is_manual FROM knowledge_document_tags"
        ).fetchall()
        assert sorted(tags) == sorted(
            [
                (docs[0], "northgate solar", True),
                (docs[1], "northgate solar", False),
                (docs[2], "ardent co", False),
            ]
        )


def test_0125_agents_answer_from_documents_unless_turned_off(empty_db: str) -> None:
    """A workspace that never had the knowledge base (no row, no plan ever,
    nothing read; files held before a plan count as nothing read) gets the
    new default on its agents; one that has or had it keeps what its agents
    had. New agents start on."""
    _run_alembic(empty_db, ["upgrade", "0124"])
    url = _to_libpq_url(to_sync_url(empty_db))
    no_docs, with_docs, held, kb_on = (
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
        "33333333-3333-3333-3333-333333333333",
        "44444444-4444-4444-4444-444444444444",
    )
    had_plan, never_paid = (
        "55555555-5555-5555-5555-555555555555",
        "66666666-6666-6666-6666-666666666666",
    )
    agents = {
        "aaaaaaaa-0000-0000-0000-000000000001": (no_docs, False),
        "aaaaaaaa-0000-0000-0000-000000000002": (with_docs, False),
        "aaaaaaaa-0000-0000-0000-000000000003": (with_docs, True),
        "aaaaaaaa-0000-0000-0000-000000000004": (held, False),
        "aaaaaaaa-0000-0000-0000-000000000005": (kb_on, False),
        "aaaaaaaa-0000-0000-0000-000000000006": (had_plan, False),
        "aaaaaaaa-0000-0000-0000-000000000007": (never_paid, False),
    }
    with psycopg.connect(url, autocommit=True) as conn:
        for agent, (org, on) in agents.items():
            conn.execute(
                "INSERT INTO agents (id, organization_id, name, system_prompt, "
                "knowledge) VALUES (%s, %s, %s, 'Help.', %s)",
                (agent, org, f"Desk {agent[-1]}", on),
            )
        docs = {}
        for org, status in ((with_docs, "ready"), (held, "held")):
            upload = conn.execute(
                "INSERT INTO file_uploads (organization_id, purpose, filename, "
                "content_type, s3_key) VALUES (%s, 'knowledge_document', "
                "'faq.md', 'text/markdown', %s) RETURNING id",
                (org, f"{org}/faq.md"),
            ).fetchone()[0]
            docs[org] = conn.execute(
                "INSERT INTO knowledge_documents (organization_id, "
                "file_upload_id, name, content_type, size_bytes, status) "
                "VALUES (%s, %s, 'faq.md', 'text/markdown', 1, %s) RETURNING id",
                (org, upload, status),
            ).fetchone()[0]
        conn.execute(
            "INSERT INTO knowledge_pieces (document_id, organization_id, "
            "ordinal, text, terms) VALUES (%s, %s, 0, 'Open nine to five.', 'open')",
            (docs[with_docs], with_docs),
        )
        conn.execute(
            "INSERT INTO organization_knowledge (organization_id) VALUES (%s)",
            (kb_on,),
        )
        for org, paid in ((had_plan, True), (never_paid, False)):
            plan = conn.execute(
                "INSERT INTO organization_plans (organization_id, tier, "
                "step_hours, billing_interval, status, stripe_customer_id, "
                "stripe_subscription_id, started_at, current_period_end, "
                "ended_at) VALUES (%s, 'pro', 10, 'month', 'canceled', "
                "'cus_x', %s, now() - interval '40 days', "
                "now() - interval '5 days', now() - interval '5 days') "
                "RETURNING id",
                (org, f"sub_{org[:4]}"),
            ).fetchone()[0]
            if paid:
                conn.execute(
                    "INSERT INTO plan_allowances (organization_id, plan_id, "
                    "period_start, period_end, included_minutes, "
                    "included_texts, included_emails, included_numbers) "
                    "VALUES (%s, %s, now() - interval '40 days', "
                    "now() - interval '10 days', 600, 0, 0, 1)",
                    (org, plan),
                )

    _run_alembic(empty_db, ["upgrade", "0125"])
    with psycopg.connect(url, autocommit=True) as conn:
        got = dict(conn.execute("SELECT id::text, knowledge FROM agents").fetchall())
        assert got == {
            "aaaaaaaa-0000-0000-0000-000000000001": True,
            "aaaaaaaa-0000-0000-0000-000000000002": False,
            "aaaaaaaa-0000-0000-0000-000000000003": True,
            "aaaaaaaa-0000-0000-0000-000000000004": True,
            "aaaaaaaa-0000-0000-0000-000000000005": False,
            "aaaaaaaa-0000-0000-0000-000000000006": False,
            "aaaaaaaa-0000-0000-0000-000000000007": True,
        }
        new = conn.execute(
            "INSERT INTO agents (organization_id, name, system_prompt) VALUES "
            "(%s, 'New', 'Help.') RETURNING knowledge",
            (with_docs,),
        ).fetchone()[0]
        assert new is True
    _run_alembic(empty_db, ["downgrade", "0124"])


def test_0129_knowledge_file_bytes(empty_db: str) -> None:
    """0129 raises the file limit to 100 MB. Rows at the old default move
    with it; a row with its own limit keeps it."""
    url = _to_libpq_url(to_sync_url(empty_db))
    read = "SELECT max_file_bytes FROM organization_knowledge ORDER BY max_documents"
    mib = 1024 * 1024
    _run_alembic(empty_db, ["upgrade", "0128"])
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO organization_knowledge (organization_id, max_documents) "
            "VALUES (gen_random_uuid(), 1)"
        )
        conn.execute(
            "INSERT INTO organization_knowledge (organization_id, max_documents, "
            "max_file_bytes) VALUES (gen_random_uuid(), 2, %s)",
            (5 * mib,),
        )
    _run_alembic(empty_db, ["upgrade", "0129"])
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO organization_knowledge (organization_id, max_documents) "
            "VALUES (gen_random_uuid(), 3)"
        )
        assert conn.execute(read).fetchall() == [(100 * mib,), (5 * mib,), (100 * mib,)]
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE organization_knowledge SET max_file_bytes = %s",
                (100 * mib + 1,),
            )
    _run_alembic(empty_db, ["downgrade", "0128"])
    with psycopg.connect(url) as conn:
        assert conn.execute(read).fetchall() == [(20 * mib,), (5 * mib,), (20 * mib,)]
