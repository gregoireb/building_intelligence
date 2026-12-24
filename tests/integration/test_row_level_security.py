"""Row-level security on tenant-owned tables (ADR 0001, plan step 7).

Runs as the NOSUPERUSER NOBYPASSRLS app role of the test session, like production.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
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
    PROJECT_SCOPED_TABLE_NAMES,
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
from backend.db.emission_factors import create_dataset, insert_factors
from backend.db.roles import provision_roles
from backend.db.tenancy import TenantContext, provision_user, tenant_tx
from tests.conftest import SeededTenants, ThrowAwayDatabase

# Tables that are deliberately not tenant-owned (read before the tenant is known).
NOT_TENANT_OWNED = {*SHARED_TABLE_NAMES, "schema_migrations"}
BREAK_GLASS_QUAL = "( SELECT app_break_glass_active() AS app_break_glass_active)"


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
        carbon = create_carbon_report(conn, project, file_id, "concrete", 1.0)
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
        dataset = create_dataset(
            conn,
            {"name": f"Factors of {tenant.slug}", "dataset_version": "1", "licence_name": "test", "commercial_use_allowed": True},
        )
        insert_factors(
            conn,
            dataset,
            [{"material_key": "test material", "declared_unit": "m3", "kgco2e_per_unit": 1.0,
              "lifecycle_modules": "A1-A3", "data_quality_tier": "default", "aliases": []}],
        )
        factor = conn.execute("SELECT id FROM emission_factors WHERE dataset_id = %s", (dataset,)).fetchone()["id"]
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
        "emission_factor_datasets": dataset,
        "emission_factors": factor,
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
            "INSERT INTO carbon_reports (tenant_id, project_id, material, volume_m3) VALUES (%s, %s, 'x', 1)",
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
        "emission_factor_datasets": (
            "INSERT INTO emission_factor_datasets (tenant_id, name, dataset_version, licence_name, commercial_use_allowed) "
            "VALUES (%s, 'smuggled', '1', 'x', true)",
            (tenant_id,),
        ),
        "emission_factors": (
            "INSERT INTO emission_factors (tenant_id, dataset_id, material_key, declared_unit, kgco2e_per_unit, data_quality_tier) "
            "VALUES (%s, %s, 'smuggled', 'kg', 1, 'default')",
            (tenant_id, other["emission_factor_datasets"]),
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
    "emission_factor_datasets",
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
        policies = {
            policy["policyname"]: policy
            for policy in connection.execute(
                "SELECT policyname, permissive, cmd, qual, with_check FROM pg_policies "
                "WHERE schemaname = 'public' AND tablename = %s",
                (row["relname"],),
            ).fetchall()
        }
        expected = {"tenant_isolation", "ops_break_glass"}
        if row["relname"] in PROJECT_SCOPED_TABLE_NAMES:
            expected.add("project_access")
        # Exactly these: an extra permissive policy would widen access.
        assert set(policies) == expected, row["relname"]
        for policy in policies.values():
            assert policy["cmd"] == "ALL", (row["relname"], policy)
        tenant_policy, ops_policy = policies["tenant_isolation"], policies["ops_break_glass"]
        assert tenant_policy["permissive"] == "PERMISSIVE"
        assert tenant_policy["qual"] == "(tenant_id = app_current_tenant())", row["relname"]
        assert tenant_policy["with_check"] == "(tenant_id = app_current_tenant())", row["relname"]
        assert ops_policy["permissive"] == "PERMISSIVE"
        assert ops_policy["qual"] == BREAK_GLASS_QUAL and ops_policy["with_check"] == BREAK_GLASS_QUAL, row["relname"]
        if "project_access" in policies:
            assert policies["project_access"]["permissive"] == "RESTRICTIVE", row["relname"]


def test_every_table_with_a_project_has_the_membership_policy(connection: psycopg.Connection) -> None:
    """A new tenant table carrying project_id must be listed in PROJECT_SCOPED_TABLE_NAMES."""
    rows = connection.execute(
        "SELECT table_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND column_name = 'project_id' ORDER BY table_name"
    ).fetchall()
    # project_memberships is the access control list itself (tenant-scoped only).
    assert {row["table_name"] for row in rows} - {"project_memberships"} == set(PROJECT_SCOPED_TABLE_NAMES) - {"projects"}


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


# --- project membership (core/0015, ADR 0002 "Optional hardening") ---------------------------


@dataclass(frozen=True)
class ProjectWorld:
    """Tenant A with two projects (rows in every project table) and users of every kind."""

    visible: int  # project where `member` holds a role
    hidden: int  # project where `member` holds none
    users: dict[str, uuid.UUID]
    tenant: TenantContext

    def as_user(self, name: str) -> TenantContext:
        return TenantContext(self.tenant.tenant_id, self.tenant.slug, self.users[name])


def _project_rows(conn: psycopg.Connection, project: int, slug: str) -> None:
    dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    file_id = create_file(conn, project, "report.pdf", "pdf", file_path="/legacy/report.pdf")
    chunk = create_chunk(conn, project, file_id, "pdf", f"secret of {slug}")
    upsert_chunk_embedding(conn, chunk, [0.1] * dim)
    create_chat_message(conn, project, "user", "question")
    create_carbon_report(conn, project, file_id, "concrete", 1.0)
    create_pipeline_run(conn, project, file_id, "success")
    corpus = create_corpus(conn, {"name": f"Norms of {slug}", "licence_name": "licence"})
    enable_corpus_for_project(conn, project, corpus)


@pytest.fixture()
def project_world(connection: psycopg.Connection, two_tenants: SeededTenants) -> ProjectWorld:
    from backend.core.rbac import ProjectRole, TenantRole
    from backend.db.memberships import add_project_member, update_tenant_membership, upsert_tenant_membership

    users = {
        name: provision_user(connection, issuer="https://idp.test/projects", subject=name)
        for name in ("member", "outsider", "admin", "auditor", "disabled")
    }
    seed = two_tenants.a  # seeding context: every project
    with tenant_tx(connection, seed):
        roles = {"admin": TenantRole.TENANT_ADMIN, "auditor": TenantRole.AUDITOR}
        for name, user in users.items():
            upsert_tenant_membership(connection, user, roles.get(name, TenantRole.MEMBER))
        visible = create_project(connection, name="Visible")
        hidden = create_project(connection, name="Hidden")
        for project in (visible, hidden):
            _project_rows(connection, project, f"project {project}")
        add_project_member(connection, visible, users["member"], ProjectRole.INSPECTOR)
        add_project_member(connection, visible, users["disabled"], ProjectRole.PROJECT_MANAGER)
        add_project_member(connection, hidden, users["admin"], ProjectRole.VIEWER)
        update_tenant_membership(connection, users["disabled"], status="disabled")
    with tenant_tx(connection, two_tenants.b):  # another tenant's project, never visible
        _project_rows(connection, create_project(connection, name="Other tenant"), "tenant-b")
    return ProjectWorld(visible=visible, hidden=hidden, users=users, tenant=two_tenants.a)


def _project_ids(conn: psycopg.Connection, table: str) -> set[int]:
    column = "id" if table == "projects" else "project_id"
    return {row["p"] for row in conn.execute(f"SELECT DISTINCT {column} AS p FROM {table}").fetchall()}


@pytest.mark.parametrize("table", PROJECT_SCOPED_TABLE_NAMES)
def test_project_rows_follow_project_membership(
    connection: psycopg.Connection, project_world: ProjectWorld, table: str
) -> None:
    """Defence in depth: even if an API check were skipped, the database only returns the rows
    of the projects the user may see."""
    world = project_world
    both = {world.visible, world.hidden}
    expected = {
        "member": {world.visible},  # project role on `visible` only
        "outsider": set(),  # tenant member without any project role
        "admin": both,  # tenant-wide roles see every project of the tenant
        "auditor": both,
        "disabled": set(),  # disabled membership: project roles no longer count
    }
    for name, projects in expected.items():
        with tenant_tx(connection, world.as_user(name), read_only=True):
            assert _project_ids(connection, table) == projects, name
    # No user and no declared job: nothing (fail closed).
    with tenant_tx(connection, TenantContext(world.tenant.tenant_id, world.tenant.slug), read_only=True):
        assert _project_ids(connection, table) == set()
    # A declared job sees every project of its tenant, still never another tenant's.
    with tenant_tx(connection, world.as_user("outsider").for_job("test"), read_only=True):
        assert _project_ids(connection, table) == both


def test_non_member_cannot_write_project_rows(connection: psycopg.Connection, project_world: ProjectWorld) -> None:
    world = project_world
    outsider = world.as_user("outsider")
    with tenant_tx(connection, outsider):
        for table in PROJECT_SCOPED_TABLE_NAMES:
            column = "id" if table == "projects" else "project_id"
            assert connection.execute(f"UPDATE {table} SET tenant_id = tenant_id WHERE {column} = %s", (world.visible,)).rowcount == 0
            assert connection.execute(f"DELETE FROM {table} WHERE {column} = %s", (world.visible,)).rowcount == 0
    for insert in (
        lambda: create_chat_message(connection, world.visible, "user", "smuggled question"),
        lambda: create_file(connection, world.visible, "x.pdf", "pdf", file_path="/x"),
        lambda: create_chunk(connection, world.visible, None, "pdf", "smuggled"),
        lambda: create_pipeline_run(connection, world.visible, None, "success"),
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="project_access"):
            with tenant_tx(connection, outsider):
                insert()
    # A member writes in their project.
    with tenant_tx(connection, world.as_user("member")):
        create_chat_message(connection, world.visible, "user", "allowed question")


def test_creator_creates_a_project_then_needs_a_membership(
    connection: psycopg.Connection, project_world: ProjectWorld
) -> None:
    from backend.core.rbac import ProjectRole
    from backend.db.memberships import add_project_member

    world = project_world
    with tenant_tx(connection, world.as_user("outsider")):
        project = create_project(connection, name="Mine")  # created_by = the user: insert allowed
        assert connection.execute("SELECT count(*) AS n FROM projects WHERE id = %s", (project,)).fetchone()["n"] == 0
        add_project_member(connection, project, world.users["outsider"], ProjectRole.PROJECT_MANAGER)
        assert _project_ids(connection, "projects") == {project}
    # Creating a project in somebody else's name is refused.
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="project_access"):
        with tenant_tx(connection, world.as_user("member")):
            connection.execute(
                "INSERT INTO projects (name, created_by) VALUES ('forged', %s)", (world.users["admin"],)
            )


def test_project_exists_check_reveals_only_a_boolean(connection: psycopg.Connection, project_world: ProjectWorld) -> None:
    world = project_world
    with tenant_tx(connection, world.as_user("outsider"), read_only=True):
        exists = connection.execute(
            "SELECT app_project_exists(%s) AS hidden, app_project_exists(-1) AS missing", (world.hidden,)
        ).fetchone()
        assert exists == {"hidden": True, "missing": False}
        # The temporary scope does not leak into the rest of the transaction.
        assert connection.execute("SELECT app_all_projects_reason() AS r").fetchone()["r"] is None
        assert _project_ids(connection, "projects") == set()


def test_background_ingestion_works_for_a_non_member_context(
    connection: psycopg.Connection, project_world: ProjectWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The orchestrator declares itself a job: it ingests whatever the user's memberships when
    it runs (e.g. the uploader was removed from the project meanwhile)."""
    import asyncio

    from pathlib import Path

    from backend.core.types import SourceType
    from backend.pipeline.connectors.base import Chunk, ConnectorStatus, ExtractionResult, ValidationReport
    from backend.pipeline.orchestrator import ingest_file

    world = project_world
    dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)

    class _Connector:
        def run(self) -> ExtractionResult:
            chunk = Chunk(text="Crack on the north facade.", source_type=SourceType.PDF, source_id="pdf:1", metadata={})
            return ExtractionResult(
                status=ConnectorStatus.SUCCESS, chunks=[chunk], validation=ValidationReport(is_valid=True)
            )

    def _embed(chunks):  # noqa: ANN001, ANN202
        for chunk in chunks:
            chunk.embedding = [0.02] * dim
        return chunks

    monkeypatch.setattr("backend.pipeline.orchestrator.detect_file_type", lambda _path: SourceType.PDF)
    monkeypatch.setattr("backend.pipeline.orchestrator._get_connector", lambda *_a, **_k: _Connector())
    monkeypatch.setattr("backend.pipeline.orchestrator.embed_chunks", _embed)
    with tenant_tx(connection, world.tenant):
        file_id = create_file(connection, world.hidden, "late.pdf", "pdf", file_path="/late.pdf", status="pending")

    outsider = world.as_user("outsider")  # no role on `hidden`
    result = asyncio.run(
        ingest_file(project_id=world.hidden, file_id=file_id, file_path=Path("/late.pdf"), conn=connection, tenant=outsider)
    )
    assert result["status"] == "success" and result["chunk_count"] == 1, result
    with tenant_tx(connection, world.tenant, read_only=True):
        assert connection.execute(
            "SELECT count(*) AS n FROM chunk_embeddings e JOIN chunks c ON c.id = e.chunk_id WHERE c.file_id = %s",
            (file_id,),
        ).fetchone()["n"] == 1
        assert connection.execute("SELECT status FROM files WHERE id = %s", (file_id,)).fetchone()["status"] == "success"
    with tenant_tx(connection, outsider, read_only=True):  # and the user still sees nothing of it
        assert connection.execute("SELECT count(*) AS n FROM chunks WHERE file_id = %s", (file_id,)).fetchone()["n"] == 0


def test_all_projects_reason_must_not_be_blank(connection: psycopg.Connection, two_tenants: SeededTenants) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        with tenant_tx(connection, TenantContext(two_tenants.a.tenant_id, all_projects="  ")):
            pass


# --- tenant registry (core/0015, ADR 0001 hardening) ------------------------------------------


def test_app_role_cannot_enumerate_the_tenant_registry(
    connection: psycopg.Connection, two_tenants: SeededTenants
) -> None:
    assert connection.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"] == 0
    with tenant_tx(connection, two_tenants.a, read_only=True):
        assert [row["slug"] for row in connection.execute("SELECT slug FROM tenants").fetchall()] == ["tenant-a"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("SELECT count(*) FROM tenant_identities")
    for statement in (
        "UPDATE tenants SET status = 'suspended'",
        "DELETE FROM tenants",
        "INSERT INTO tenants (slug, name) VALUES ('evil', 'Evil')",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(statement)


def test_registry_lookups_answer_one_question_each(
    connection: psycopg.Connection, two_tenants: SeededTenants
) -> None:
    from backend.db.tenancy import find_tenants_by_ids, find_tenants_for_identity, get_tenant_by_slug

    from tests.conftest import TEST_OIDC_ISSUER

    assert [r["slug"] for r in find_tenants_for_identity(connection, TEST_OIDC_ISSUER, ["org-b", "org-a", "x"])] == [
        "tenant-a",
        "tenant-b",
    ]
    assert find_tenants_for_identity(connection, "https://other.test", ["org-a"]) == []
    ids = [str(two_tenants.b.tenant_id), str(uuid.uuid4())]
    assert [r["slug"] for r in find_tenants_by_ids(connection, ids)] == ["tenant-b"]
    assert get_tenant_by_slug(connection, "tenant-a")["id"] == two_tenants.a.tenant_id
    assert get_tenant_by_slug(connection, "nope") is None
    # At most 64 values per call: no bulk probing.
    many = [str(uuid.uuid4()) for _ in range(64)] + [str(two_tenants.a.tenant_id)]
    assert find_tenants_by_ids(connection, many) == []
    functions = connection.execute(
        "SELECT p.proname, p.prosecdef, has_function_privilege('public', p.oid, 'EXECUTE') AS public_exec "
        "FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'tenant\\_lookup\\_%'"
    ).fetchall()
    assert {f["proname"] for f in functions} == {"tenant_lookup_by_identity", "tenant_lookup_by_ids", "tenant_lookup_by_slug"}
    assert all(f["prosecdef"] and not f["public_exec"] for f in functions)


# --- break-glass role bi_ops (core/0015) ----------------------------------------------------------


def _ops_connection(admin_url: str) -> psycopg.Connection:
    """A superuser session acting as bi_ops (`SET ROLE`), as an operator's own login role would."""
    conn = get_connection(admin_url)
    conn.execute("SET ROLE bi_ops")
    return conn


def test_bi_ops_role_is_nologin_and_cannot_bypass_rls(connection: psycopg.Connection) -> None:
    role = connection.execute(
        "SELECT rolcanlogin, rolsuper, rolbypassrls, pg_has_role(current_user, oid, 'MEMBER') AS app_is_member "
        "FROM pg_roles WHERE rolname = 'bi_ops'"
    ).fetchone()
    assert role == {"rolcanlogin": False, "rolsuper": False, "rolbypassrls": False, "app_is_member": False}
    # The runtime role can neither open a window nor read the log.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("SELECT ops_break_glass_begin('INC-1 trying to escalate')")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("SELECT count(*) FROM ops_access_log")
    # Setting the session token by hand gives nothing either.
    connection.execute("SELECT set_config('app.break_glass_token', %s, false)", (str(uuid.uuid4()),))
    assert connection.execute("SELECT app_break_glass_active() AS a").fetchone()["a"] is False


def test_break_glass_window_is_required_and_logged(
    empty_database: ThrowAwayDatabase, connection: psycopg.Connection, seeded  # noqa: ANN001
) -> None:
    ids_a, ids_b = seeded
    with _ops_connection(empty_database.admin_url) as ops:
        # Without an open window bi_ops is an ordinary role: RLS shows nothing.
        for table in ("projects", "chunks", "tenants", "tenant_identities"):
            assert ops.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0, table
        with pytest.raises(psycopg.errors.RaiseException, match="reason"):
            ops.execute("SELECT ops_break_glass_begin('short')")
        with pytest.raises(psycopg.errors.RaiseException, match="4 hours"):
            ops.execute("SELECT ops_break_glass_begin('INC-42 corrupted chunk rows', interval '1 day')")
        # A window opened in the current transaction does not count (a rollback would erase it).
        with ops.transaction(force_rollback=True):
            ops.execute("SELECT ops_break_glass_begin('INC-42 corrupted chunk rows')")
            assert ops.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 0
        window = ops.execute("SELECT ops_break_glass_begin('INC-42 corrupted chunk rows') AS id").fetchone()["id"]
        projects = {row["id"] for row in ops.execute("SELECT id FROM projects").fetchall()}
        assert {ids_a["projects"], ids_b["projects"]} <= projects  # across tenants
        assert ops.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"] >= 3
        assert ops.execute("SELECT count(*) AS n FROM tenant_identities").fetchone()["n"] >= 2
        assert ops.execute("SELECT ops_break_glass_end() AS n").fetchone()["n"] == 1
        assert ops.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 0
        log = ops.execute(
            "SELECT event, session_role, acting_role, reason, begin_id FROM ops_access_log "
            "WHERE id = %s OR begin_id = %s ORDER BY id",
            (window, window),
        ).fetchall()
        assert [(row["event"], row["acting_role"]) for row in log] == [("begin", "bi_ops"), ("end", "bi_ops")]
        assert log[0]["session_role"] == ops.info.user and log[0]["reason"] == "INC-42 corrupted chunk rows"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ops.execute("UPDATE ops_access_log SET reason = 'rewritten'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ops.execute("DELETE FROM ops_access_log")
    with get_connection(empty_database.owner_url) as owner:  # append-only for the owner too
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            owner.execute("DELETE FROM ops_access_log")
