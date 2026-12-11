"""Make the hail-mail name prefix optional.

A hail-mail address was always ``<workspace>+<name>@<base>``. The name (the
part after the ``+``) is now optional: with ``local_prefix_name`` NULL the
address is the bare ``<workspace>@<base>``. Inbound mail already routes on
the workspace prefix alone, so receiving does not change.

* ``email_domains_prefix_kind_consistency``: a hail_mail row needs only the
  workspace prefix. Its name prefix is NULL or not empty, so an empty name
  never stands in for a bare address.
* ``retired_hail_mail_addresses`` keeps its primary key. A retired bare
  address is stored with ``local_prefix_name = ''``.
* The guard function compares a new name with ``COALESCE(name, '')``, builds
  its message without the ``+`` for a bare address, and refuses a bare
  address on an older row whose workspace prefix is a role name (such as
  ``postmaster``): that bare address belongs to the operator of the base
  domain. The retire function stores ``''`` for a bare address.

Downgrade restores the 0090 functions and the old CHECK. It stops while a
hail_mail row has no name prefix: give each such row a name first. Retired
rows with an empty name stay; the old functions read them as a name that
no request can send.

Revision ID: 0104
Revises: 0103
"""

from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None

# Copied here so this migration never changes when the code does. A test
# checks these match hailhq.core.models.
GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION email_domains_guard_hail_mail_head() RETURNS trigger AS $$
DECLARE
    newest_org uuid;
    head_changed boolean;
BEGIN
    -- Claiming a head and releasing it must run one after the other. Otherwise
    -- a claim can read no retirement record, then commit just after the release
    -- and take the head. The lock is taken here, before the row changes: taken
    -- only after the change, a release and a claim would deadlock on the unique
    -- index. Heads are locked in sorted order for the same reason.
    IF TG_OP = 'DELETE' THEN
        IF OLD.kind = 'hail_mail' THEN
            PERFORM pg_advisory_xact_lock(hashtext(OLD.local_prefix_workspace));
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.kind <> 'hail_mail'
       OR (TG_OP = 'UPDATE'
           AND NEW.local_prefix_workspace IS NOT DISTINCT FROM OLD.local_prefix_workspace
           AND NEW.local_prefix_name IS NOT DISTINCT FROM OLD.local_prefix_name) THEN
        RETURN NEW;
    END IF;
    head_changed := TG_OP = 'INSERT'
        OR NEW.local_prefix_workspace IS DISTINCT FROM OLD.local_prefix_workspace;
    IF head_changed AND NEW.local_prefix_workspace = ANY (ARRAY[
           'abuse', 'admin', 'administrator', 'ftp', 'hostmaster',
           'info', 'is', 'it', 'mailer-daemon', 'marketing', 'mis',
           'news', 'noc', 'postmaster', 'root', 'sales', 'security',
           'ssl-admin', 'ssl-administrator', 'ssladmin',
           'ssladministrator', 'sslwebmaster', 'support', 'sysadmin',
           'usenet', 'uucp', 'webmaster', 'www'
       ]) THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'hail-mail workspace prefix ' || NEW.local_prefix_workspace || ' is reserved';
    END IF;
    -- An older row with a role-name head keeps its name: the bare role address
    -- belongs to the operator of the base domain.
    IF NEW.local_prefix_name IS NULL
       AND NEW.local_prefix_workspace = ANY (ARRAY[
           'abuse', 'admin', 'administrator', 'ftp', 'hostmaster',
           'info', 'is', 'it', 'mailer-daemon', 'marketing', 'mis',
           'news', 'noc', 'postmaster', 'root', 'sales', 'security',
           'ssl-admin', 'ssl-administrator', 'ssladmin',
           'ssladministrator', 'sslwebmaster', 'support', 'sysadmin',
           'usenet', 'uucp', 'webmaster', 'www'
       ]) THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'hail-mail address ' || NEW.local_prefix_workspace || ' is reserved';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext(head))
       FROM (SELECT DISTINCT head
               FROM unnest(ARRAY[OLD.local_prefix_workspace, NEW.local_prefix_workspace]) AS head
              WHERE head IS NOT NULL
              ORDER BY head) AS heads;
    -- Only the org that gave the head up last may take it back.
    IF head_changed THEN
        SELECT r.organization_id INTO newest_org
          FROM retired_hail_mail_addresses r
         WHERE r.local_prefix_workspace = NEW.local_prefix_workspace
         ORDER BY r.retired_at DESC, r.organization_id
         LIMIT 1;
        IF FOUND AND newest_org <> NEW.organization_id THEN
            RAISE EXCEPTION USING ERRCODE = '23505',
                MESSAGE = 'hail-mail workspace prefix ' || NEW.local_prefix_workspace || ' is retired';
        END IF;
    END IF;
    -- A new tail must not claim the exact address another org gave up: ingest
    -- would then hold mail that was meant for that org. A bare address is
    -- recorded with an empty tail.
    IF EXISTS (
           SELECT 1 FROM retired_hail_mail_addresses r
            WHERE r.local_prefix_workspace = NEW.local_prefix_workspace
              AND r.local_prefix_name = COALESCE(NEW.local_prefix_name, '')
              AND r.organization_id <> NEW.organization_id) THEN
        RAISE EXCEPTION USING ERRCODE = '23505',
            MESSAGE = 'hail-mail address ' || NEW.local_prefix_workspace
                || COALESCE('+' || NEW.local_prefix_name, '') || ' is retired';
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql
"""
RETIRE_FUNCTION = """
CREATE OR REPLACE FUNCTION email_domains_retire_hail_mail() RETURNS trigger AS $$
BEGIN
    IF OLD.kind = 'hail_mail'
       AND (TG_OP = 'DELETE'
            OR NEW.local_prefix_workspace IS DISTINCT FROM OLD.local_prefix_workspace) THEN
        -- The guard already holds this lock on any normal path. It stays here
        -- so a release can never run unserialized, even with the guard disabled.
        PERFORM pg_advisory_xact_lock(hashtext(OLD.local_prefix_workspace));
        -- clock_timestamp, not now(): two rewrites in one transaction need an
        -- order, and the newest record decides who may take the head back.
        -- A bare address is recorded with an empty tail (part of the key).
        INSERT INTO retired_hail_mail_addresses
            (local_prefix_workspace, local_prefix_name, organization_id, retired_at)
        VALUES (OLD.local_prefix_workspace, COALESCE(OLD.local_prefix_name, ''),
                OLD.organization_id, clock_timestamp())
        ON CONFLICT (local_prefix_workspace, local_prefix_name, organization_id)
        DO UPDATE SET retired_at = EXCLUDED.retired_at;
    END IF;
    RETURN NULL;
END
$$ LANGUAGE plpgsql
"""

# The 0090 versions, for downgrade.
OLD_GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION email_domains_guard_hail_mail_head() RETURNS trigger AS $$
DECLARE
    newest_org uuid;
    head_changed boolean;
BEGIN
    -- Claiming a head and releasing it must run one after the other. Otherwise
    -- a claim can read no retirement record, then commit just after the release
    -- and take the head. The lock is taken here, before the row changes: taken
    -- only after the change, a release and a claim would deadlock on the unique
    -- index. Heads are locked in sorted order for the same reason.
    IF TG_OP = 'DELETE' THEN
        IF OLD.kind = 'hail_mail' THEN
            PERFORM pg_advisory_xact_lock(hashtext(OLD.local_prefix_workspace));
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.kind <> 'hail_mail'
       OR (TG_OP = 'UPDATE'
           AND NEW.local_prefix_workspace IS NOT DISTINCT FROM OLD.local_prefix_workspace
           AND NEW.local_prefix_name IS NOT DISTINCT FROM OLD.local_prefix_name) THEN
        RETURN NEW;
    END IF;
    head_changed := TG_OP = 'INSERT'
        OR NEW.local_prefix_workspace IS DISTINCT FROM OLD.local_prefix_workspace;
    IF head_changed AND NEW.local_prefix_workspace = ANY (ARRAY[
           'abuse', 'admin', 'administrator', 'ftp', 'hostmaster',
           'info', 'is', 'it', 'mailer-daemon', 'marketing', 'mis',
           'news', 'noc', 'postmaster', 'root', 'sales', 'security',
           'ssl-admin', 'ssl-administrator', 'ssladmin',
           'ssladministrator', 'sslwebmaster', 'support', 'sysadmin',
           'usenet', 'uucp', 'webmaster', 'www'
       ]) THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'hail-mail workspace prefix ' || NEW.local_prefix_workspace || ' is reserved';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext(head))
       FROM (SELECT DISTINCT head
               FROM unnest(ARRAY[OLD.local_prefix_workspace, NEW.local_prefix_workspace]) AS head
              WHERE head IS NOT NULL
              ORDER BY head) AS heads;
    -- Only the org that gave the head up last may take it back.
    IF head_changed THEN
        SELECT r.organization_id INTO newest_org
          FROM retired_hail_mail_addresses r
         WHERE r.local_prefix_workspace = NEW.local_prefix_workspace
         ORDER BY r.retired_at DESC, r.organization_id
         LIMIT 1;
        IF FOUND AND newest_org <> NEW.organization_id THEN
            RAISE EXCEPTION USING ERRCODE = '23505',
                MESSAGE = 'hail-mail workspace prefix ' || NEW.local_prefix_workspace || ' is retired';
        END IF;
    END IF;
    -- A new tail must not claim the exact address another org gave up: ingest
    -- would then hold mail that was meant for that org.
    IF EXISTS (
           SELECT 1 FROM retired_hail_mail_addresses r
            WHERE r.local_prefix_workspace = NEW.local_prefix_workspace
              AND r.local_prefix_name = NEW.local_prefix_name
              AND r.organization_id <> NEW.organization_id) THEN
        RAISE EXCEPTION USING ERRCODE = '23505',
            MESSAGE = 'hail-mail address ' || NEW.local_prefix_workspace || '+'
                || NEW.local_prefix_name || ' is retired';
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql
"""
OLD_RETIRE_FUNCTION = """
CREATE OR REPLACE FUNCTION email_domains_retire_hail_mail() RETURNS trigger AS $$
BEGIN
    IF OLD.kind = 'hail_mail'
       AND (TG_OP = 'DELETE'
            OR NEW.local_prefix_workspace IS DISTINCT FROM OLD.local_prefix_workspace) THEN
        -- The guard already holds this lock on any normal path. It stays here
        -- so a release can never run unserialized, even with the guard disabled.
        PERFORM pg_advisory_xact_lock(hashtext(OLD.local_prefix_workspace));
        -- clock_timestamp, not now(): two rewrites in one transaction need an
        -- order, and the newest record decides who may take the head back.
        INSERT INTO retired_hail_mail_addresses
            (local_prefix_workspace, local_prefix_name, organization_id, retired_at)
        VALUES (OLD.local_prefix_workspace, OLD.local_prefix_name, OLD.organization_id,
                clock_timestamp())
        ON CONFLICT (local_prefix_workspace, local_prefix_name, organization_id)
        DO UPDATE SET retired_at = EXCLUDED.retired_at;
    END IF;
    RETURN NULL;
END
$$ LANGUAGE plpgsql
"""

BARE_ROWS_EXIST = """
DO $$
BEGIN
    IF EXISTS (
           SELECT 1 FROM email_domains
            WHERE kind = 'hail_mail' AND local_prefix_name IS NULL) THEN
        RAISE EXCEPTION 'hail-mail rows without a name prefix exist; give each a name first';
    END IF;
END
$$
"""


def _prefix_kind_check(hail_mail_name_rule: str) -> None:
    op.drop_constraint("email_domains_prefix_kind_consistency", "email_domains")
    op.create_check_constraint(
        "email_domains_prefix_kind_consistency",
        "email_domains",
        "(kind = 'hail_mail' AND local_prefix_workspace IS NOT NULL "
        f"AND {hail_mail_name_rule}) "
        "OR (kind = 'custom' AND local_prefix_workspace IS NULL "
        "AND local_prefix_name IS NULL)",
    )


def upgrade() -> None:
    _prefix_kind_check("(local_prefix_name IS NULL OR local_prefix_name <> '')")
    op.execute(GUARD_FUNCTION)
    op.execute(RETIRE_FUNCTION)


def downgrade() -> None:
    op.execute("LOCK TABLE email_domains IN ACCESS EXCLUSIVE MODE")
    op.execute(BARE_ROWS_EXIST)
    op.execute(OLD_GUARD_FUNCTION)
    op.execute(OLD_RETIRE_FUNCTION)
    _prefix_kind_check("local_prefix_name IS NOT NULL")
