"""Plain-SQL schema migration runner (ADR 0003).

Migrations are ordered `.sql` files, namespaced per module:

    backend/db/migrations/<module_key>/NNNN_<name>.sql

Applied migrations are tracked in `schema_migrations(module_key, version, name, checksum,
applied_at)`. The runner

- holds a session advisory lock, so concurrent runners (several API replicas starting with
  `DB_MIGRATE_ON_STARTUP=apply`, a CLI run during a deploy) apply each migration once;
- applies every migration in its own transaction together with its `schema_migrations` row;
- stores a SHA-256 checksum of each file and refuses to run (or to start the API) when an
  applied migration has been edited afterwards: write a new migration instead.

Modules run in `MIGRATION_SOURCES` order (core first), files in version order.

Template variables: `{{EMBEDDING_DIM}}` is replaced by the vector dimension of the configured
`EMBEDDING_MODEL`. The checksum covers the file as written, not the rendered SQL.

Migrations run as the schema owner (`DATABASE_MIGRATION_URL`, role `bi_owner`), never as the
runtime role. CLI (from the repository root, or `backend/` with `PYTHONPATH=..`):

    python -m backend.db.migrate upgrade [--database-url URL]
    python -m backend.db.migrate status  [--database-url URL]
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model

logger = logging.getLogger(__name__)

MIGRATIONS_ROOT = Path(__file__).resolve().parent / "migrations"
MIGRATIONS_TABLE = "schema_migrations"
# Arbitrary constant identifying the migration lock ("BI_MIGRT" in ASCII).
ADVISORY_LOCK_KEY = 0x42495F4D49475254
_FILENAME_RE = re.compile(r"^(?P<version>\d{4})_(?P<name>[a-z0-9_]+)\.sql$")


class MigrationError(RuntimeError):
    """Raised when migrations are missing on disk, edited after being applied, or pending."""


@dataclass(frozen=True)
class MigrationSource:
    """A module's migration directory. Modules (ADR 0003) register theirs after `core`."""

    module_key: str
    directory: Path


MIGRATION_SOURCES: tuple[MigrationSource, ...] = (
    MigrationSource("core", MIGRATIONS_ROOT / "core"),
)


@dataclass(frozen=True)
class Migration:
    """One migration file."""

    module_key: str
    version: int
    name: str
    path: Path
    checksum: str

    @property
    def label(self) -> str:
        return f"{self.module_key}/{self.version:04d}_{self.name}"

    def render(self) -> str:
        """Return the SQL with template variables substituted."""
        sql_text = self.path.read_text(encoding="utf-8")
        dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
        return sql_text.replace("{{EMBEDDING_DIM}}", str(dim))


@dataclass(frozen=True)
class MigrationState:
    """Status of one migration known on disk and/or in the database."""

    module_key: str
    version: int
    name: str
    state: str  # "applied", "pending", "modified" (checksum mismatch) or "unknown" (DB only)
    applied_at: str = ""

    @property
    def label(self) -> str:
        return f"{self.module_key}/{self.version:04d}_{self.name}"


def discover_migrations(sources: Sequence[MigrationSource] | None = None) -> list[Migration]:
    """List migration files in apply order (module order, then version)."""
    migrations: list[Migration] = []
    for source in sources if sources is not None else MIGRATION_SOURCES:
        if not source.directory.is_dir():
            msg = f"Migration directory for module '{source.module_key}' not found: {source.directory}"
            raise MigrationError(msg)
        seen: dict[int, Path] = {}
        module_migrations: list[Migration] = []
        for path in sorted(source.directory.glob("*.sql")):
            match = _FILENAME_RE.match(path.name)
            if match is None:
                msg = f"Invalid migration file name '{path.name}' (expected NNNN_snake_case.sql)."
                raise MigrationError(msg)
            version = int(match["version"])
            if version in seen:
                msg = f"Duplicate migration version {version:04d} in {source.module_key}: {seen[version].name}, {path.name}"
                raise MigrationError(msg)
            seen[version] = path
            module_migrations.append(
                Migration(
                    module_key=source.module_key,
                    version=version,
                    name=match["name"],
                    path=path,
                    checksum=hashlib.sha256(path.read_bytes()).hexdigest(),
                )
            )
        migrations.extend(sorted(module_migrations, key=lambda item: item.version))
    return migrations


def _connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, autocommit=True, row_factory=dict_row)


def _ensure_migrations_table(conn: psycopg.Connection) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} (
            module_key TEXT NOT NULL,
            version INTEGER NOT NULL,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (module_key, version)
        )
        """
    )
    # Default privileges (backend/db/roles.sql) grant DML on new tables to the runtime role;
    # the migration history must stay read-only for everyone but its owner.
    conn.execute(
        f"""
        DO $$
        DECLARE grantee_name text;
        BEGIN
            FOR grantee_name IN
                SELECT DISTINCT grantee FROM information_schema.role_table_grants
                WHERE table_schema = current_schema() AND table_name = '{MIGRATIONS_TABLE}'
                  AND privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
                  AND grantee <> 'PUBLIC'
                  AND grantee <> (SELECT pg_get_userbyid(relowner) FROM pg_class
                                  WHERE oid = to_regclass('{MIGRATIONS_TABLE}'))
            LOOP
                EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {MIGRATIONS_TABLE} FROM %I',
                               grantee_name);
            END LOOP;
        END $$
        """
    )


def _applied_rows(conn: psycopg.Connection) -> dict[tuple[str, int], dict]:
    if conn.execute("SELECT to_regclass(%s) AS reg", (MIGRATIONS_TABLE,)).fetchone()["reg"] is None:
        return {}
    rows = conn.execute(
        f"SELECT module_key, version, name, checksum, applied_at FROM {MIGRATIONS_TABLE}"
    ).fetchall()
    return {(row["module_key"], int(row["version"])): row for row in rows}


def migration_status(
    conn: psycopg.Connection, migrations: Sequence[Migration] | None = None
) -> list[MigrationState]:
    """Compare migration files with `schema_migrations` (read-only; works as the runtime role)."""
    migrations = discover_migrations() if migrations is None else migrations
    applied = _applied_rows(conn)
    states: list[MigrationState] = []
    for migration in migrations:
        row = applied.pop((migration.module_key, migration.version), None)
        if row is None:
            states.append(MigrationState(migration.module_key, migration.version, migration.name, "pending"))
            continue
        state = "applied" if row["checksum"] == migration.checksum else "modified"
        states.append(
            MigrationState(
                migration.module_key, migration.version, migration.name, state, str(row["applied_at"])
            )
        )
    for (module_key, version), row in sorted(applied.items()):
        states.append(MigrationState(module_key, version, row["name"], "unknown", str(row["applied_at"])))
    return states


def _raise_on_modified(states: Sequence[MigrationState]) -> None:
    modified = [state.label for state in states if state.state == "modified"]
    if modified:
        msg = (
            f"Applied migrations were edited after being applied: {', '.join(modified)}. "
            "Restore the original files and add a new migration instead."
        )
        raise MigrationError(msg)


def verify_migrations(conn: psycopg.Connection) -> list[MigrationState]:
    """Raise `MigrationError` unless every migration on disk is applied unchanged."""
    states = migration_status(conn)
    _raise_on_modified(states)
    pending = [state.label for state in states if state.state == "pending"]
    if pending:
        msg = (
            f"Database has {len(pending)} pending migration(s): {', '.join(pending)}. Run "
            "`python -m backend.db.migrate upgrade` with DATABASE_MIGRATION_URL (schema owner), "
            "or set DB_MIGRATE_ON_STARTUP=apply in development."
        )
        raise MigrationError(msg)
    for state in states:
        if state.state == "unknown":
            logger.warning("Migration %s is applied in the database but missing on disk.", state.label)
    return states


def upgrade(database_url: str | None = None) -> list[Migration]:
    """Apply pending migrations; return the ones applied by this call.

    Parameters:
        database_url: Owner connection string. Defaults to `settings.migration_database_url`.
    """
    migrations = discover_migrations()
    applied_now: list[Migration] = []
    with _connect(database_url or settings.migration_database_url) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        try:
            _ensure_migrations_table(conn)
            # Read the state only after taking the lock: a concurrent runner may have just
            # applied some of them.
            states = migration_status(conn, migrations)
            _raise_on_modified(states)
            pending = {
                (state.module_key, state.version) for state in states if state.state == "pending"
            }
            for migration in migrations:
                if (migration.module_key, migration.version) not in pending:
                    continue
                logger.info("Applying migration %s", migration.label)
                with conn.transaction():
                    conn.execute(migration.render())
                    conn.execute(
                        f"INSERT INTO {MIGRATIONS_TABLE} (module_key, version, name, checksum) "
                        "VALUES (%s, %s, %s, %s)",
                        (migration.module_key, migration.version, migration.name, migration.checksum),
                    )
                applied_now.append(migration)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
    return applied_now


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m backend.db.migrate", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("upgrade", "Apply pending migrations (as the schema owner)."),
        ("status", "List migrations and their state; exit 1 unless up to date."),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument(
            "--database-url",
            help="Connection string (default: DATABASE_MIGRATION_URL, falling back to DATABASE_URL).",
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parser().parse_args(argv)
    url = args.database_url or settings.migration_database_url
    try:
        if args.command == "upgrade":
            applied = upgrade(url)
            for migration in applied:
                print(f"applied  {migration.label}")
            print(f"{len(applied)} migration(s) applied; database is up to date.")
            return 0
        with _connect(url) as conn:
            states = migration_status(conn)
        for state in states:
            print(f"{state.state:<9}{state.label}  {state.applied_at}".rstrip())
        up_to_date = all(state.state in {"applied", "unknown"} for state in states)
        print("Database is up to date." if up_to_date else "Database is NOT up to date.")
        return 0 if up_to_date else 1
    except (MigrationError, psycopg.Error) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
