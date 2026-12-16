"""Database checks run at API startup (replaces the former `init_db()`).

1. `DB_MIGRATE_ON_STARTUP=apply`: apply pending migrations as the owner role
   (`DATABASE_MIGRATION_URL`). Otherwise migrations are only verified.
2. Runtime-role guard (ADR 0001): the `DATABASE_URL` role must not be a superuser, have
   BYPASSRLS (directly or through a role it belongs to), or own application tables, because
   row-level security does not apply to such roles.
3. The runtime role must be able to read and write every application table.
4. Every migration on disk is applied unchanged (`backend.db.migrate.verify_migrations`).
5. The stored embedding dimension matches `EMBEDDING_MODEL`.
"""

from __future__ import annotations

import logging

from backend.core.config import settings
from backend.core.paths import PROJECT_FILES_DIR
from backend.db import migrate
from backend.db.database import TABLE_NAMES, Connection, check_embedding_dimension, get_connection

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
    """Fail fast when the runtime role lacks DML on an application table."""
    rows = conn.execute(
        """
        SELECT t AS name FROM unnest(%s::text[]) AS t
        WHERE to_regclass(t) IS NULL
           OR NOT has_table_privilege(current_user, to_regclass(t), 'SELECT, INSERT, UPDATE, DELETE')
        """,
        (list(TABLE_NAMES),),
    ).fetchall()
    if rows:
        names = ", ".join(row["name"] for row in rows)
        msg = (
            f"DATABASE_URL role cannot read/write tables: {names}. Grant them to the app role "
            "(python -m backend.db.roles, see docs/database.md)."
        )
        raise RuntimeError(msg)


def prepare_database() -> None:
    """Apply (dev) or verify migrations, then check the runtime connection is usable and safe."""
    PROJECT_FILES_DIR.mkdir(parents=True, exist_ok=True)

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
