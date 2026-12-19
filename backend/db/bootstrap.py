"""Database checks run at API startup (replaces the former `init_db()`).

1. `DB_MIGRATE_ON_STARTUP=apply`: apply pending migrations as the owner role
   (`DATABASE_MIGRATION_URL`). Otherwise migrations are only verified.
2. Runtime-role guard (ADR 0001): the `DATABASE_URL` role must not be a superuser, have
   BYPASSRLS (directly or through a role it belongs to), or own application tables, because
   row-level security does not apply to such roles.
3. The runtime role must be able to read and write every application table.
   It must only *read* the tenant registry (`tenants`, RLS: its own tenant), only insert into
   and read the audit log (`audit_events`), have no privilege at all on the local-account
   credential tables, `tenant_identities` and `ops_access_log`, and be able to execute the
   `local_auth_*` and `tenant_lookup_*` functions that front them. It must not be a member of
   the break-glass role `bi_ops`.
4. Every migration on disk is applied unchanged (`backend.db.migrate.verify_migrations`).
5. The stored embedding dimension matches `EMBEDDING_MODEL`.
6. Development mode (AUTH_ENABLED=false): the AUTH_DEV_TENANT tenant exists (created with the
   owner role when DB_MIGRATE_ON_STARTUP=apply).
"""

from __future__ import annotations

import logging

import psycopg

from backend.core.config import settings
from backend.db import migrate
from backend.db.database import (
    APPEND_ONLY_TABLE_NAMES,
    PRIVATE_TABLE_NAMES,
    READ_ONLY_TABLE_NAMES,
    TABLE_NAMES,
    Connection,
    check_embedding_dimension,
    get_connection,
)
from backend.db.tenancy import create_tenant, get_tenant_by_slug

logger = logging.getLogger(__name__)


class UnsafeDatabaseRoleError(RuntimeError):
    """Raised when the runtime database role would bypass row-level security."""


def runtime_role_problems(conn: Connection) -> list[str]:
    """Return why the connected role is unsafe as the runtime role (empty when it is safe)."""
    problems: list[str] = []
    role = conn.execute(
        "SELECT current_user AS name, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    if role["rolsuper"]:
        problems.append(f"role '{role['name']}' is a superuser")
    if role["rolbypassrls"]:
        problems.append(f"role '{role['name']}' has BYPASSRLS")
    privileged_parents = conn.execute(
        """
        SELECT rolname FROM pg_roles
        WHERE (rolsuper OR rolbypassrls) AND rolname <> current_user
          AND pg_has_role(current_user, oid, 'MEMBER')
        ORDER BY rolname
        """
    ).fetchall()
    if privileged_parents:
        names = ", ".join(row["rolname"] for row in privileged_parents)
        problems.append(f"role '{role['name']}' is a member of superuser/BYPASSRLS role(s): {names}")
    break_glass = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = 'bi_ops' AND pg_has_role(current_user, oid, 'MEMBER')"
    ).fetchone()
    if break_glass:
        problems.append(f"role '{role['name']}' is a member of the break-glass role bi_ops")
    if role["rolsuper"]:
        return problems  # a superuser "owns" everything; the ownership check adds nothing
    owned = conn.execute(
        """
        SELECT relname FROM pg_class
        WHERE relnamespace = to_regnamespace(current_schema()) AND relkind IN ('r', 'p')
          AND pg_has_role(current_user, relowner, 'MEMBER')
          AND relname = ANY(%s)
        ORDER BY relname
        """,
        (list(TABLE_NAMES),),
    ).fetchall()
    if owned:
        names = ", ".join(row["relname"] for row in owned)
        problems.append(
            f"role '{role['name']}' owns application tables ({names}); use the owner role for "
            "migrations only"
        )
    return problems


def check_runtime_role(conn: Connection) -> None:
    """Refuse a runtime role that bypasses row-level security, unless explicitly allowed."""
    problems = runtime_role_problems(conn)
    if not problems:
        return
    detail = "; ".join(problems)
    if settings.DB_ALLOW_PRIVILEGED_RUNTIME_ROLE:
        logger.warning("Unsafe runtime database role allowed by DB_ALLOW_PRIVILEGED_RUNTIME_ROLE: %s", detail)
        return
    msg = (
        f"Refusing to start: DATABASE_URL uses an unsafe role ({detail}). Connect as the "
        "NOSUPERUSER NOBYPASSRLS app role (bi_app); see docs/database.md."
    )
    raise UnsafeDatabaseRoleError(msg)


def check_table_privileges(conn: Connection) -> None:
    """Fail fast when the runtime role lacks DML on an application table, or can write the
    read-only tenant registry, or rewrite the append-only audit log."""
    restricted = {*READ_ONLY_TABLE_NAMES, *APPEND_ONLY_TABLE_NAMES, *PRIVATE_TABLE_NAMES}
    writable = [name for name in TABLE_NAMES if name not in restricted]
    rows = conn.execute(
        """
        SELECT t AS name FROM unnest(%s::text[]) AS t
        WHERE to_regclass(t) IS NULL
           OR NOT has_table_privilege(current_user, to_regclass(t), 'SELECT, INSERT, UPDATE, DELETE')
        UNION ALL
        SELECT t FROM unnest(%s::text[]) AS t
        WHERE to_regclass(t) IS NULL OR NOT has_table_privilege(current_user, to_regclass(t), 'SELECT')
        UNION ALL
        SELECT t FROM unnest(%s::text[]) AS t
        WHERE to_regclass(t) IS NULL OR NOT has_table_privilege(current_user, to_regclass(t), 'SELECT, INSERT')
        """,
        (writable, list(READ_ONLY_TABLE_NAMES), list(APPEND_ONLY_TABLE_NAMES)),
    ).fetchall()
    if rows:
        names = ", ".join(row["name"] for row in rows)
        msg = (
            f"DATABASE_URL role cannot read/write tables: {names}. Grant them to the app role "
            "(python -m backend.db.roles, see docs/database.md)."
        )
        raise RuntimeError(msg)
    writes = conn.execute(
        """
        SELECT t AS name FROM unnest(%s::text[]) AS t
        WHERE has_table_privilege(current_user, to_regclass(t), 'INSERT, UPDATE, DELETE, TRUNCATE')
        """,
        (list(READ_ONLY_TABLE_NAMES),),
    ).fetchall()
    if writes and not settings.DB_ALLOW_PRIVILEGED_RUNTIME_ROLE:
        names = ", ".join(row["name"] for row in writes)
        msg = (
            f"DATABASE_URL role can write the tenant registry ({names}); it must be read-only for "
            "the app role. Re-run python -m backend.db.roles (see docs/database.md)."
        )
        raise UnsafeDatabaseRoleError(msg)
    rewrites = conn.execute(
        """
        SELECT t AS name FROM unnest(%s::text[]) AS t
        WHERE has_table_privilege(current_user, to_regclass(t), 'UPDATE, DELETE, TRUNCATE')
        """,
        (list(APPEND_ONLY_TABLE_NAMES),),
    ).fetchall()
    if rewrites and not settings.DB_ALLOW_PRIVILEGED_RUNTIME_ROLE:
        names = ", ".join(row["name"] for row in rewrites)
        msg = (
            f"DATABASE_URL role can update or delete the append-only table(s) {names}. Re-run "
            "python -m backend.db.roles (see docs/database.md)."
        )
        raise UnsafeDatabaseRoleError(msg)
    check_credential_privileges(conn)


def check_credential_privileges(conn: Connection) -> None:
    """The runtime role must not touch the private tables (credentials, identity mappings,
    break-glass log) directly, only through functions."""
    readable = conn.execute(
        """
        SELECT t AS name FROM unnest(%s::text[]) AS t
        WHERE to_regclass(t) IS NOT NULL
          AND has_table_privilege(current_user, to_regclass(t), 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE')
        """,
        (list(PRIVATE_TABLE_NAMES),),
    ).fetchall()
    if readable and not settings.DB_ALLOW_PRIVILEGED_RUNTIME_ROLE:
        names = ", ".join(row["name"] for row in readable)
        msg = (
            f"DATABASE_URL role has privileges on the private table(s) {names}; it must reach them "
            "only through the local_auth_* / tenant_lookup_* functions. Re-run python -m backend.db.roles."
        )
        raise UnsafeDatabaseRoleError(msg)
    missing = conn.execute(
        """
        SELECT p.oid::regprocedure::text AS name FROM pg_proc p
        WHERE p.pronamespace = to_regnamespace(current_schema())
          AND (p.proname LIKE 'local\\_auth\\_%' OR p.proname IN ('tenant_set_name', 'audit_events_purge', 'audit_events_purge_all')
               OR p.proname LIKE 'tenant\\_lookup\\_%')
          AND NOT has_function_privilege(current_user, p.oid, 'EXECUTE')
        ORDER BY 1
        """
    ).fetchall()
    if missing:
        names = ", ".join(row["name"] for row in missing)
        msg = f"DATABASE_URL role cannot execute {names}. Re-run python -m backend.db.roles (see docs/database.md)."
        raise RuntimeError(msg)


def ensure_dev_tenant() -> None:
    """In development mode, make sure the AUTH_DEV_TENANT tenant exists.

    The runtime role cannot create tenants: with DB_MIGRATE_ON_STARTUP=apply the owner role
    (DATABASE_MIGRATION_URL) creates it, otherwise startup fails with the command to run.
    """
    if settings.AUTH_ENABLED:
        return
    slug = settings.AUTH_DEV_TENANT
    with get_connection() as conn:
        if get_tenant_by_slug(conn, slug) is not None:
            return
    if settings.DB_MIGRATE_ON_STARTUP != "apply":
        msg = (
            f"AUTH_DEV_TENANT '{slug}' does not exist. Create it with "
            f"`python -m backend.tenants create {slug} --name ...` or use the 'default' tenant."
        )
        raise RuntimeError(msg)
    with get_connection(settings.migration_database_url) as owner_conn:
        try:
            create_tenant(owner_conn, slug, f"Development tenant {slug}")
            logger.info("Created development tenant '%s'.", slug)
        except psycopg.errors.UniqueViolation:  # created concurrently by another replica
            pass


def prepare_database() -> None:
    """Apply (dev) or verify migrations, then check the runtime connection is usable and safe."""
    (settings.STORAGE_ROOT / "tenants").mkdir(parents=True, exist_ok=True)

    if settings.DB_MIGRATE_ON_STARTUP == "apply":
        applied = migrate.upgrade(settings.migration_database_url)
        if applied:
            logger.info("Applied %d migration(s): %s", len(applied), ", ".join(m.label for m in applied))

    conn = get_connection()
    try:
        check_runtime_role(conn)
        migrate.verify_migrations(conn)
        check_table_privileges(conn)
        check_embedding_dimension(conn)
    finally:
        conn.close()
    ensure_dev_tenant()
