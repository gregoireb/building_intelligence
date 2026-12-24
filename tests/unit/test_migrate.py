"""Tests for the SQL migration runner (backend/db/migrate.py)."""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from backend.db import migrate
from backend.db.database import TABLE_NAMES, create_project, get_connection, list_projects
from backend.db.tenancy import DEFAULT_TENANT_SLUG, tenant_context_for_slug, tenant_tx
from backend.db.migrate import MigrationError, MigrationSource, discover_migrations, migration_status, upgrade
from backend.db.roles import RoleCredentials, provision_roles
from tests.conftest import ThrowAwayDatabase

CORE_LABELS = [
    "core/0001_baseline",
    "core/0002_chat_messages_provenance",
    "core/0003_tenancy",
    "core/0004_row_level_security",
    "core/0005_file_storage_key",
    "core/0006_rbac_memberships",
    "core/0007_audit_events",
    "core/0008_local_accounts",
    "core/0009_local_mfa",
    "core/0010_auth_sessions_housekeeping",
    "core/0011_tenant_display_names",
    "core/0012_tenant_modules",
    "core/0013_file_content_hash",
    "core/0014_licensed_corpora",
    "core/0015_rls_hardening",
    "core/0016_audit_retention",
    "core/0017_auth_followups",
    "core/0018_emission_factors",
]
# Migrations equivalent to the DDL the former init_db() ran (pre-tenancy databases).
LEGACY_LABELS = CORE_LABELS[:2]


def _states(url: str) -> dict[str, str]:
    with get_connection(url) as conn:
        return {state.label: state.state for state in migration_status(conn)}


def _copy_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use a copy of the core migrations as the only migration source."""
    directory = tmp_path / "core"
    shutil.copytree(migrate.MIGRATIONS_ROOT / "core", directory)
    monkeypatch.setattr(migrate, "MIGRATION_SOURCES", (MigrationSource("core", directory),))
    return directory


def _next_name(directory: Path, name: str) -> str:
    """File name for a migration after the existing ones."""
    versions = [int(path.name[:4]) for path in directory.glob("*.sql")]
    return f"{max(versions, default=0) + 1:04d}_{name}.sql"


def test_discover_orders_core_migrations() -> None:
    labels = [migration.label for migration in discover_migrations()]
    assert labels[: len(CORE_LABELS)] == CORE_LABELS


def test_discover_rejects_bad_names(tmp_path: Path) -> None:
    (tmp_path / "1_bad.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="Invalid migration file name"):
        discover_migrations([MigrationSource("core", tmp_path)])


def test_upgrade_fresh_database_is_idempotent(empty_database: ThrowAwayDatabase) -> None:
    assert set(_states(empty_database.owner_url).values()) == {"pending"}

    applied = upgrade(empty_database.owner_url)
    assert [migration.label for migration in applied] == CORE_LABELS
    assert upgrade(empty_database.owner_url) == []
    assert _states(empty_database.app_url) == dict.fromkeys(CORE_LABELS, "applied")

    with get_connection(empty_database.app_url) as conn:
        tables = {
            row["table_name"]
            for row in conn.execute(
                # pg_class, not information_schema: the app role has no privilege on the
                # credential tables, which information_schema would hide.
                "SELECT relname AS table_name FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')"
            ).fetchall()
        }
        column = conn.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'chat_messages' AND column_name = 'provenance'"
        ).fetchone()
    assert set(TABLE_NAMES) | {"schema_migrations"} <= tables
    assert column["data_type"] == "jsonb"


def test_baseline_adopts_legacy_database(empty_database: ThrowAwayDatabase, db_test_roles) -> None:  # noqa: ANN001
    """A database built by the former init_db() (as superuser) is adopted without data loss."""
    owner, app = db_test_roles
    with psycopg.connect(empty_database.admin_url, autocommit=True, row_factory=dict_row) as admin:
        for migration in discover_migrations():  # same DDL init_db() used to run, no history
            if migration.label in LEGACY_LABELS:
                admin.execute(migration.render())
        legacy_id = admin.execute("INSERT INTO projects (name) VALUES ('legacy') RETURNING id").fetchone()["id"]
        chunk_id = admin.execute(
            "INSERT INTO chunks (project_id, source_type, text) VALUES (%s, 'pdf', 'old') RETURNING id", (legacy_id,)
        ).fetchone()["id"]
        admin.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedding) SELECT %s, array_fill(0.1, ARRAY[a.atttypmod])::vector "
            "FROM pg_attribute a WHERE a.attrelid = 'chunk_embeddings'::regclass AND a.attname = 'embedding'",
            (chunk_id,),
        )
        assert admin.execute("SELECT to_regclass('schema_migrations') AS reg").fetchone()["reg"] is None
        provision_roles(admin, owner, app)  # documented adoption step: transfer ownership
        owners = admin.execute(
            "SELECT DISTINCT pg_get_userbyid(relowner) AS owner FROM pg_class "
            "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'S', 'i')"
        ).fetchall()
    assert {row["owner"] for row in owners} == {owner.name}

    assert [migration.label for migration in upgrade(empty_database.owner_url)] == CORE_LABELS
    with get_connection(empty_database.app_url) as conn:
        tenant = tenant_context_for_slug(conn, DEFAULT_TENANT_SLUG).for_job("test_adoption")
        with tenant_tx(conn, tenant):
            create_project(conn, name="after adoption")
            assert {row["name"] for row in list_projects(conn)} == {"legacy", "after adoption"}
            # Backfill: existing rows (embeddings included) belong to the default tenant.
            embedding = conn.execute(
                "SELECT tenant_id, project_id FROM chunk_embeddings WHERE chunk_id = %s", (chunk_id,)
            ).fetchone()
            assert (embedding["tenant_id"], embedding["project_id"]) == (tenant.tenant_id, legacy_id)
        assert list_projects(conn) == []  # outside a tenant transaction: nothing visible


def test_edited_migration_is_rejected(
    empty_database: ThrowAwayDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _copy_core(tmp_path, monkeypatch)
    upgrade(empty_database.owner_url)
    path = directory / "0002_chat_messages_provenance.sql"
    path.write_text(path.read_text() + "\n-- edited\n")

    assert _states(empty_database.owner_url)["core/0002_chat_messages_provenance"] == "modified"
    with pytest.raises(MigrationError, match="edited after being applied"):
        upgrade(empty_database.owner_url)
    with get_connection(empty_database.app_url) as conn, pytest.raises(MigrationError, match="edited"):
        migrate.verify_migrations(conn)


def test_pending_migration_fails_verify_then_applies(
    empty_database: ThrowAwayDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _copy_core(tmp_path, monkeypatch)
    upgrade(empty_database.owner_url)
    name = _next_name(directory, "add_notes")
    (directory / name).write_text("CREATE TABLE notes (id BIGSERIAL PRIMARY KEY, body TEXT);")

    with get_connection(empty_database.app_url) as conn, pytest.raises(MigrationError, match="pending"):
        migrate.verify_migrations(conn)
    assert [migration.label for migration in upgrade(empty_database.owner_url)] == [f"core/{name[:-4]}"]

    # Default privileges: a table created by the owner is usable by the app role, BIGSERIAL included.
    with get_connection(empty_database.app_url) as conn:
        migrate.verify_migrations(conn)
        conn.execute("INSERT INTO notes (body) VALUES ('ok')")
        assert conn.execute("SELECT count(*) AS n FROM notes").fetchone()["n"] == 1


def test_failing_migration_is_rolled_back(
    empty_database: ThrowAwayDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _copy_core(tmp_path, monkeypatch)
    upgrade(empty_database.owner_url)
    name = _next_name(directory, "broken")
    (directory / name).write_text("CREATE TABLE half_done (id INT);\nSELECT 1/0;")

    with pytest.raises(psycopg.errors.DivisionByZero):
        upgrade(empty_database.owner_url)
    with get_connection(empty_database.owner_url) as conn:
        assert conn.execute("SELECT to_regclass('half_done') AS reg").fetchone()["reg"] is None
    assert _states(empty_database.owner_url)[f"core/{name[:-4]}"] == "pending"


def test_concurrent_runners_apply_each_migration_once(empty_database: ThrowAwayDatabase) -> None:
    results: list[list[str]] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)

    def _run() -> None:
        try:
            barrier.wait()
            results.append([migration.label for migration in upgrade(empty_database.owner_url)])
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert sorted(label for labels in results for label in labels) == sorted(CORE_LABELS)
    with get_connection(empty_database.owner_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM schema_migrations").fetchone()["n"] == len(CORE_LABELS)


def test_app_role_privileges_are_dml_only(database_url: str) -> None:
    with get_connection(database_url) as conn:
        role = conn.execute(
            "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        assert not any(role.values())
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE TABLE app_created (id INT)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO schema_migrations (module_key, version, name, checksum) VALUES ('x', 1, 'x', 'x')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DROP TABLE projects")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("TRUNCATE projects CASCADE")
        # The tenant registry is managed by the owner (python -m backend.tenants): read-only here,
        # and (core/0015) only the transaction's own tenant is visible.
        assert conn.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"] == 0
        default = tenant_context_for_slug(conn, DEFAULT_TENANT_SLUG)
        with tenant_tx(conn, default, read_only=True):
            assert conn.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"] == 1
        for statement in (
            "INSERT INTO tenants (slug, name) VALUES ('evil', 'Evil')",
            "UPDATE tenants SET status = 'suspended'",
            "DELETE FROM tenant_identities",
            "INSERT INTO tenant_identities (tenant_id, issuer, external_id) SELECT id, 'x', 'y' FROM tenants",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_provision_roles_refuses_superuser_role(empty_database: ThrowAwayDatabase, db_test_roles) -> None:  # noqa: ANN001
    _owner, app = db_test_roles
    with psycopg.connect(empty_database.admin_url, autocommit=True) as admin:
        admin_user = admin.info.user
        with pytest.raises(psycopg.errors.RaiseException, match="superuser"):
            provision_roles(admin, RoleCredentials(admin_user, "x"), app)


def test_cli_status_and_upgrade(empty_database: ThrowAwayDatabase, capsys: pytest.CaptureFixture[str]) -> None:
    assert migrate.main(["status", "--database-url", empty_database.owner_url]) == 1
    assert "pending  core/0001_baseline" in capsys.readouterr().out
    assert migrate.main(["upgrade"]) == 0  # settings.DATABASE_MIGRATION_URL points to the owner
    assert f"{len(CORE_LABELS)} migration(s) applied" in capsys.readouterr().out
    assert migrate.main(["status", "--database-url", empty_database.app_url]) == 0
    assert "Database is up to date." in capsys.readouterr().out


def test_rbac_migration_backfills_existing_authors(
    empty_database: ThrowAwayDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """core/0006: project creators become project managers, other authors tenant members."""
    from backend.db.database import create_chat_message
    from backend.db.tenancy import TenantContext, provision_user

    directory = _copy_core(tmp_path, monkeypatch)
    later = sorted(directory.glob("*.sql"))[5:]
    staged = tmp_path / "later"
    staged.mkdir()
    for path in later:
        path.rename(staged / path.name)
    upgrade(empty_database.owner_url)  # up to 0005

    with get_connection(empty_database.app_url) as conn:
        creator = provision_user(conn, issuer="https://idp.test", subject="creator")
        asker = provision_user(conn, issuer="https://idp.test", subject="asker")
        # Before core/0015: the registry is still readable directly (no tenant_lookup_* yet).
        row = conn.execute("SELECT id, slug FROM tenants WHERE slug = %s", (DEFAULT_TENANT_SLUG,)).fetchone()
        tenant = TenantContext(row["id"], row["slug"])
        with tenant_tx(conn, TenantContext(tenant.tenant_id, tenant.slug, creator)):
            project_id = create_project(conn, name="Legacy")
            create_project(conn, name="Anonymous", description=None)
            conn.execute("UPDATE projects SET created_by = NULL WHERE name = 'Anonymous'")
        with tenant_tx(conn, TenantContext(tenant.tenant_id, tenant.slug, asker)):
            create_chat_message(conn, project_id, "user", "hello")

    for path in later:
        (staged / path.name).rename(path)
    upgrade(empty_database.owner_url)

    with get_connection(empty_database.app_url) as conn, tenant_tx(conn, tenant):
        members = {r["user_id"]: r["tenant_role"] for r in conn.execute("SELECT * FROM tenant_memberships")}
        projects = conn.execute("SELECT project_id, user_id, project_role FROM project_memberships").fetchall()
    assert members == {creator: "member", asker: "member"}
    assert [(r["project_id"], r["user_id"], r["project_role"]) for r in projects] == [
        (project_id, creator, "project_manager")
    ]
