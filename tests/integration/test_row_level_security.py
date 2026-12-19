"""Row-level security on tenant-owned tables (ADR 0001, plan step 7).

Runs as the NOSUPERUSER NOBYPASSRLS app role of the test session, like production.
"""

from __future__ import annotations

import os
from typing import Any

import psycopg
import pytest

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.audit import record_event
from backend.db.corpora import (
    allocate_corpus_file_id,
    create_corpus,
    create_corpus_chunk,
    create_corpus_file,
    enable_corpus_for_project,
    upsert_corpus_chunk_embedding,
)
from backend.db.database import (
    APPEND_ONLY_TABLE_NAMES,
    PRIVATE_TABLE_NAMES,
    SHARED_TABLE_NAMES,
    TENANT_TABLE_NAMES,
    create_carbon_report,
    create_chat_message,
    create_chunk,
    create_file,
    create_pipeline_run,
    create_project,
    get_connection,
    upsert_chunk_embedding,
    vector_literal,
)
from backend.db.roles import provision_roles
from backend.db.tenancy import TenantContext, provision_user, tenant_tx
from tests.conftest import SeededTenants, ThrowAwayDatabase

# Tables that are deliberately not tenant-owned (read before the tenant is known).
NOT_TENANT_OWNED = {*SHARED_TABLE_NAMES, "schema_migrations"}


def _seed(conn: psycopg.Connection, tenant: TenantContext) -> dict[str, int]:
    """One row in every tenant-owned table; returns their ids."""
    dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    user = provision_user(conn, issuer="https://idp.test/seed", subject=f"seed-{tenant.slug}")
    mapping = f"group-{tenant.slug}"
    with tenant_tx(conn, tenant):
        project = create_project(conn, name=f"Project of {tenant.slug}")
        file_id = create_file(conn, project, "report.pdf", "pdf", file_path="/legacy/report.pdf")
        chunk = create_chunk(conn, project, file_id, "pdf", f"secret of {tenant.slug}")
        bare_chunk = create_chunk(conn, project, file_id, "pdf", "no vector yet")
        upsert_chunk_embedding(conn, chunk, [0.1] * dim)
        message = create_chat_message(conn, project, "user", "question")
        carbon = create_carbon_report(conn, project, file_id, "concrete", 1.0, 2.0, "ICE v3")
        run = create_pipeline_run(conn, project, file_id, "success")
        conn.execute("INSERT INTO tenant_memberships (user_id) VALUES (%s)", (user,))
        conn.execute(
            "INSERT INTO project_memberships (project_id, user_id, project_role) VALUES (%s, %s, 'viewer')",
            (project, user),
        )
        conn.execute(
            "INSERT INTO tenant_role_mappings (idp_value, tenant_role) VALUES (%s, 'member')", (mapping,)
        )
        record_event(conn, "projects.create", f"project:{project}")
        audit = conn.execute("SELECT max(id) AS id FROM audit_events").fetchone()["id"]
        invitation = conn.execute(
            "INSERT INTO tenant_invitations (email, tenant_role, token_hash, expires_at) "
            "VALUES (%s, 'member', %s, now() + interval '1 day') RETURNING id",
            (f"invitee@{tenant.slug}.test", os.urandom(32)),
        ).fetchone()["id"]
        module_key = "seed_" + tenant.slug.replace("-", "_")
        conn.execute("INSERT INTO tenant_modules (module_key, enabled) VALUES (%s, false)", (module_key,))
        policy = conn.execute(
            "INSERT INTO tenant_security_policies (mfa_required) VALUES (true) RETURNING tenant_id"
        ).fetchone()["tenant_id"]
        conn.execute("INSERT INTO tenant_audit_settings (retention_days) VALUES (90)")
        corpus = create_corpus(conn, {"name": f"Norms of {tenant.slug}", "licence_name": "licence"})
        enable_corpus_for_project(conn, project, corpus)
        corpus_file = allocate_corpus_file_id(conn)
        create_corpus_file(
            conn,
            file_id=corpus_file,
            corpus_id=corpus,
            filename="norm.pdf",
            file_type="pdf",
            storage_key=f"tenants/{tenant.tenant_id}/corpora/{corpus}/files/{corpus_file}_norm.pdf",
            sha256=None,
        )
        corpus_chunk = create_corpus_chunk(conn, corpus, corpus_file, "pdf", f"norm of {tenant.slug}")
        bare_corpus_chunk = create_corpus_chunk(conn, corpus, corpus_file, "pdf", "no vector yet")
        upsert_corpus_chunk_embedding(conn, corpus_chunk, [0.1] * dim)
    return {
        "projects": project,
        "files": file_id,
        "chunks": chunk,
        "bare_chunk": bare_chunk,
        "chunk_embeddings": chunk,
        "chat_messages": message,
        "carbon_reports": carbon,
        "pipeline_runs": run,
        "tenant_memberships": user,
        "project_memberships": user,
        "tenant_role_mappings": mapping,
        "audit_events": audit,
        "tenant_invitations": invitation,
        "tenant_modules": module_key,
        "tenant_security_policies": policy,
        "tenant_audit_settings": policy,
        "corpora": corpus,
        "project_corpora": corpus,
        "corpus_files": corpus_file,
        "corpus_chunks": corpus_chunk,
        "bare_corpus_chunk": bare_corpus_chunk,
        "corpus_chunk_embeddings": corpus_chunk,
    }


def _foreign_insert(table: str, other: dict[str, int], tenant_id: Any) -> tuple[str, tuple]:
    """INSERT of a row for `tenant_id` referencing the other tenant's parents."""
    dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    project = other["projects"]
    statements: dict[str, tuple[str, tuple]] = {
        "projects": ("INSERT INTO projects (tenant_id, name) VALUES (%s, 'smuggled')", (tenant_id,)),
        "files": (
            "INSERT INTO files (tenant_id, project_id, filename, file_type, file_path) "
            "VALUES (%s, %s, 'x.pdf', 'pdf', '/x')",
            (tenant_id, project),
        ),
        "chunks": (
            "INSERT INTO chunks (tenant_id, project_id, source_type, text) VALUES (%s, %s, 'pdf', 'x')",
            (tenant_id, project),
        ),
        "chunk_embeddings": (
            "INSERT INTO chunk_embeddings (chunk_id, tenant_id, project_id, embedding) VALUES (%s, %s, %s, %s::vector)",
            (other["bare_chunk"], tenant_id, project, vector_literal([0.2] * dim)),
        ),
        "chat_messages": (
            "INSERT INTO chat_messages (tenant_id, project_id, role, content) VALUES (%s, %s, 'user', 'x')",
            (tenant_id, project),
        ),
        "carbon_reports": (
            "INSERT INTO carbon_reports (tenant_id, project_id, material, volume_m3, carbon_kgco2e, factor_source) "
            "VALUES (%s, %s, 'x', 1, 1, 'x')",
            (tenant_id, project),
        ),
        "pipeline_runs": (
            "INSERT INTO pipeline_runs (tenant_id, project_id, status) VALUES (%s, %s, 'success')",
            (tenant_id, project),
        ),
        "tenant_memberships": (
            "INSERT INTO tenant_memberships (tenant_id, user_id, tenant_role) VALUES (%s, %s, 'tenant_admin')",
            (tenant_id, other["tenant_memberships"]),
        ),
        "project_memberships": (
            "INSERT INTO project_memberships (tenant_id, project_id, user_id, project_role) "
            "VALUES (%s, %s, %s, 'project_manager')",
            (tenant_id, project, other["project_memberships"]),
        ),
        "tenant_role_mappings": (
            "INSERT INTO tenant_role_mappings (tenant_id, idp_value, tenant_role) VALUES (%s, 'smuggled', 'tenant_admin')",
            (tenant_id,),
        ),
        "audit_events": (
            "INSERT INTO audit_events (tenant_id, action, resource, outcome) VALUES (%s, 'x', 'forged', 'allowed')",
            (tenant_id,),
        ),
        "tenant_invitations": (
            "INSERT INTO tenant_invitations (tenant_id, email, tenant_role, token_hash, expires_at) "
            "VALUES (%s, 'smuggled@x.test', 'tenant_admin', %s, now() + interval '1 day')",
            (tenant_id, os.urandom(32)),
        ),
        "tenant_modules": (
            "INSERT INTO tenant_modules (tenant_id, module_key, enabled) VALUES (%s, 'smuggled', true)",
            (tenant_id,),
        ),
        "tenant_security_policies": (
            "INSERT INTO tenant_security_policies (tenant_id, mfa_required) VALUES (%s, false)",
            (tenant_id,),
        ),
        "tenant_audit_settings": (
            "INSERT INTO tenant_audit_settings (tenant_id, retention_days) VALUES (%s, 7)",
            (tenant_id,),
        ),
        "corpora": (
            "INSERT INTO corpora (tenant_id, name, licence_name) VALUES (%s, 'smuggled', 'x')",
            (tenant_id,),
        ),
        "project_corpora": (
            "INSERT INTO project_corpora (tenant_id, project_id, corpus_id) VALUES (%s, %s, %s)",
            (tenant_id, project, other["corpora"]),
        ),
        "corpus_files": (
            "INSERT INTO corpus_files (tenant_id, corpus_id, filename, file_type, storage_key) "
            "VALUES (%s, %s, 'x.pdf', 'pdf', 'tenants/' || %s || '/corpora/' || %s || '/files/1_x.pdf')",
            (tenant_id, other["corpora"], str(tenant_id), other["corpora"]),
        ),
        "corpus_chunks": (
            "INSERT INTO corpus_chunks (tenant_id, corpus_id, file_id, source_type, text) VALUES (%s, %s, %s, 'pdf', 'x')",
            (tenant_id, other["corpora"], other["corpus_files"]),
        ),
        "corpus_chunk_embeddings": (
            "INSERT INTO corpus_chunk_embeddings (chunk_id, tenant_id, corpus_id, embedding) VALUES (%s, %s, %s, %s::vector)",
            (other["bare_corpus_chunk"], tenant_id, other["corpora"], vector_literal([0.2] * dim)),
        ),
    }
    return statements[table]


def _id_column(table: str) -> str:
    return {
        "chunk_embeddings": "chunk_id",
        "tenant_memberships": "user_id",
        "project_memberships": "user_id",
        "tenant_role_mappings": "idp_value",
        "tenant_modules": "module_key",
        "tenant_security_policies": "tenant_id",
        "tenant_audit_settings": "tenant_id",
        "project_corpora": "corpus_id",
        "corpus_chunk_embeddings": "chunk_id",
    }.get(table, "id")


# Tables whose parents are shared (users) or that have none: no cross-tenant parent to point at.
NO_TENANT_PARENT = {
    "projects",
    "tenant_memberships",
    "tenant_role_mappings",
    "audit_events",
    "tenant_invitations",
    "tenant_modules",
    "tenant_security_policies",
    "tenant_audit_settings",
    "corpora",
}
# Tables the app role cannot UPDATE or DELETE at all (audit log).
REWRITABLE_TENANT_TABLES = [t for t in TENANT_TABLE_NAMES if t not in APPEND_ONLY_TABLE_NAMES]


@pytest.fixture()
def seeded(connection: psycopg.Connection, two_tenants: SeededTenants) -> tuple[dict, dict]:
    return _seed(connection, two_tenants.a), _seed(connection, two_tenants.b)


# --- catalog --------------------------------------------------------------------------------


def test_every_tenant_table_has_forced_rls_with_both_clauses(connection: psycopg.Connection) -> None:
    """A new table without tenant_id + forced RLS + USING/WITH CHECK policy fails here."""
    tables = connection.execute(
        """
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
               EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id'
                       AND a.attnotnull AND NOT a.attisdropped) AS has_tenant_id
        FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
        ORDER BY c.relname
        """
    ).fetchall()
    tenant_owned = [row for row in tables if row["relname"] not in NOT_TENANT_OWNED]

    assert {row["relname"] for row in tenant_owned} == set(TENANT_TABLE_NAMES)
    for row in tenant_owned:
        assert row["has_tenant_id"], row["relname"]
        assert row["relrowsecurity"] and row["relforcerowsecurity"], row["relname"]
        policies = connection.execute(
            "SELECT policyname, permissive, cmd, qual, with_check FROM pg_policies "
            "WHERE schemaname = 'public' AND tablename = %s",
            (row["relname"],),
        ).fetchall()
        assert policies, row["relname"]
        for policy in policies:
            # Only the generic tenant policy: an extra permissive policy would widen access.
            assert policy["cmd"] == "ALL", (row["relname"], policy)
            assert policy["qual"] == "(tenant_id = app_current_tenant())", (row["relname"], policy)
            assert policy["with_check"] == "(tenant_id = app_current_tenant())", (row["relname"], policy)


def test_shared_tables_carry_no_tenant_data(connection: psycopg.Connection) -> None:
    rows = connection.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = ANY(%s) AND column_name IN ('project_id', 'text', 'content')",
        (list(SHARED_TABLE_NAMES),),
    ).fetchall()
    assert rows == []


# --- fail closed ------------------------------------------------------------------------------


def test_no_tenant_set_sees_zero_rows(connection: psycopg.Connection, seeded) -> None:  # noqa: ANN001
    for table in TENANT_TABLE_NAMES:
        assert connection.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0, table


def test_no_tenant_set_cannot_write(connection: psycopg.Connection, seeded) -> None:  # noqa: ANN001
    with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.NotNullViolation)):
        create_project(connection, name="orphan")
    for table in REWRITABLE_TENANT_TABLES:
        assert connection.execute(f"UPDATE {table} SET tenant_id = tenant_id").rowcount == 0, table
        assert connection.execute(f"DELETE FROM {table}").rowcount == 0, table


def test_owner_role_is_subject_to_rls_too(
    empty_database: ThrowAwayDatabase, connection: psycopg.Connection, seeded  # noqa: ANN001
) -> None:
    """FORCE ROW LEVEL SECURITY: the table owner sees nothing without a tenant."""
    with get_connection(empty_database.owner_url) as owner:
        for table in TENANT_TABLE_NAMES:
            assert owner.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0, table


def test_each_tenant_sees_only_its_rows(connection: psycopg.Connection, two_tenants: SeededTenants, seeded) -> None:  # noqa: ANN001
    ids_a, ids_b = seeded
    for tenant, own, other in ((two_tenants.a, ids_a, ids_b), (two_tenants.b, ids_b, ids_a)):
        with tenant_tx(connection, tenant):
            for table in TENANT_TABLE_NAMES:
                column = _id_column(table)
                visible = {row["v"] for row in connection.execute(f"SELECT {column} AS v FROM {table}").fetchall()}
                assert own[table] in visible, table
                assert other[table] not in visible, table
                tenants = connection.execute(f"SELECT DISTINCT tenant_id FROM {table}").fetchall()
                assert [row["tenant_id"] for row in tenants] == [tenant.tenant_id], table


# --- WITH CHECK / USING on writes ------------------------------------------------------------


@pytest.mark.parametrize("table", TENANT_TABLE_NAMES)
def test_cross_tenant_insert_is_rejected(
    connection: psycopg.Connection, two_tenants: SeededTenants, seeded, table: str  # noqa: ANN001
) -> None:
    _ids_a, ids_b = seeded
    query, params = _foreign_insert(table, ids_b, two_tenants.b.tenant_id)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
        with tenant_tx(connection, two_tenants.a):
            connection.execute(query, params)


@pytest.mark.parametrize("table", [t for t in TENANT_TABLE_NAMES if t not in NO_TENANT_PARENT])
def test_own_tenant_row_cannot_point_at_another_tenants_parent(
    connection: psycopg.Connection, two_tenants: SeededTenants, seeded, table: str  # noqa: ANN001
) -> None:
    """Composite foreign keys: even with a valid tenant_id, a child cannot reference B's project."""
    _ids_a, ids_b = seeded
    query, params = _foreign_insert(table, ids_b, two_tenants.a.tenant_id)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with tenant_tx(connection, two_tenants.a):
            connection.execute(query, params)


@pytest.mark.parametrize("table", REWRITABLE_TENANT_TABLES)
def test_cross_tenant_update_is_rejected(
    connection: psycopg.Connection, two_tenants: SeededTenants, seeded, table: str  # noqa: ANN001
) -> None:
    ids_a, ids_b = seeded
    column = _id_column(table)
    # Moving an own row to another tenant violates WITH CHECK.
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
        with tenant_tx(connection, two_tenants.a):
            connection.execute(
                f"UPDATE {table} SET tenant_id = %s WHERE {column} = %s", (two_tenants.b.tenant_id, ids_a[table])
            )
    # Another tenant's rows are not visible to UPDATE / DELETE (USING).
    with tenant_tx(connection, two_tenants.a):
        assert connection.execute(
            f"UPDATE {table} SET tenant_id = tenant_id WHERE {column} = %s", (ids_b[table],)
        ).rowcount == 0
        assert connection.execute(f"DELETE FROM {table} WHERE {column} = %s", (ids_b[table],)).rowcount == 0
    with tenant_tx(connection, two_tenants.b):
        assert connection.execute(f"SELECT count(*) AS n FROM {table} WHERE {column} = %s", (ids_b[table],)).fetchone()["n"] == 1


# --- tenant_tx ---------------------------------------------------------------------------------


def test_tenant_setting_is_transaction_scoped(connection: psycopg.Connection, two_tenants: SeededTenants, seeded) -> None:  # noqa: ANN001
    with tenant_tx(connection, two_tenants.a):
        assert connection.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 1
        assert connection.execute("SELECT app_current_tenant() AS t").fetchone()["t"] == two_tenants.a.tenant_id
    assert connection.execute("SELECT app_current_tenant() AS t").fetchone()["t"] is None
    assert connection.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 0


def test_tenant_tx_cannot_be_nested_or_switched(connection: psycopg.Connection, two_tenants: SeededTenants) -> None:
    with tenant_tx(connection, two_tenants.a):
        with pytest.raises(RuntimeError, match="nested"):
            with tenant_tx(connection, two_tenants.b):
                pass
    with pytest.raises(TypeError):
        with tenant_tx(connection, two_tenants.a.tenant_id):  # type: ignore[arg-type]
            pass


def test_read_only_tenant_tx(connection: psycopg.Connection, two_tenants: SeededTenants) -> None:
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        with tenant_tx(connection, two_tenants.a, read_only=True):
            create_project(connection, name="nope")


# --- runtime role ------------------------------------------------------------------------------


def test_app_role_cannot_bypass_rls(connection: psycopg.Connection) -> None:
    role = connection.execute(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    assert not role["rolsuper"] and not role["rolbypassrls"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("ALTER TABLE projects DISABLE ROW LEVEL SECURITY")
    # row_security = off does not bypass policies: a filtered query errors out instead.
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
        with connection.transaction():
            connection.execute("SET LOCAL row_security = off")
            connection.execute("SELECT count(*) FROM projects")


def test_reprovisioning_roles_keeps_registry_read_only_and_rls(
    empty_database: ThrowAwayDatabase, db_test_roles, connection: psycopg.Connection, seeded  # noqa: ANN001
) -> None:
    owner, app = db_test_roles
    with psycopg.connect(empty_database.admin_url, autocommit=True) as admin:
        provision_roles(admin, owner, app)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("UPDATE tenants SET status = 'suspended'")
    assert connection.execute("SELECT count(*) AS n FROM chunks").fetchone()["n"] == 0
    _assert_credentials_private(connection)


def _assert_credentials_private(connection: psycopg.Connection) -> None:
    for table in PRIVATE_TABLE_NAMES:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(f"SELECT count(*) FROM {table}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(f"DELETE FROM {table}")
    functions = connection.execute(
        "SELECT p.oid::regprocedure::text AS name, p.prosecdef, "
        "has_function_privilege(current_user, p.oid, 'EXECUTE') AS can_execute, "
        "has_function_privilege('public', p.oid, 'EXECUTE') AS public_can_execute "
        "FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'local\\_auth\\_%'"
    ).fetchall()
    assert len(functions) >= 10
    for function in functions:
        assert function["prosecdef"] and function["can_execute"], function
        assert not function["public_can_execute"], function


def test_app_role_cannot_read_credential_tables(connection: psycopg.Connection) -> None:
    """Password hashes and token hashes are only reachable through the local_auth_* functions."""
    _assert_credentials_private(connection)


# --- append-only audit log --------------------------------------------------------------------


def test_audit_log_is_append_only(
    empty_database: ThrowAwayDatabase, connection: psycopg.Connection, two_tenants: SeededTenants, seeded  # noqa: ANN001
) -> None:
    ids_a, _ids_b = seeded
    statements = (
        "UPDATE audit_events SET outcome = 'denied'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    )
    for statement in statements:  # the app role has no UPDATE/DELETE/TRUNCATE privilege
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with tenant_tx(connection, two_tenants.a):
                connection.execute(statement)
    with get_connection(empty_database.owner_url) as owner:  # the owner is stopped by the trigger
        for statement in statements:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                with tenant_tx(owner, two_tenants.a):
                    owner.execute(statement)
    with tenant_tx(connection, two_tenants.a):
        assert connection.execute(
            "SELECT outcome FROM audit_events WHERE id = %s", (ids_a["audit_events"],)
        ).fetchone()["outcome"] == "allowed"
