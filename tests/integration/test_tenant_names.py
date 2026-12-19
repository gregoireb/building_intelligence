"""Tenant display names (ticket #213): migration 0011, CLI, /me, /me/access, admin rename."""

from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend.db.database import get_connection
from backend.db.tenancy import get_tenant_by_slug, rename_current_tenant, tenant_tx
from backend.main import app
from backend.tenants import main as tenants_cli
from tests.conftest import ADMIN_ROLE, CREATOR_ROLE, FakeOIDCProvider, SeededTenants, ThrowAwayDatabase


@pytest.fixture()
def client(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider):
    with TestClient(app) as test_client:
        yield test_client


def _auth(provider: FakeOIDCProvider, **claims) -> dict[str, str]:  # noqa: ANN003
    return {"Authorization": f"Bearer {provider.token(**claims)}"}


BOTH = {"sub": "carol", "organization": {"org-a": {}, "org-b": {}}, "roles": [ADMIN_ROLE]}


# --- schema ---------------------------------------------------------------------------------------


def test_name_defaults_to_the_slug_and_is_trimmed(empty_database: ThrowAwayDatabase, database_url: str) -> None:
    with get_connection(empty_database.owner_url) as owner:
        assert owner.execute("INSERT INTO tenants (slug) VALUES ('no-name') RETURNING name").fetchone()["name"] == "no-name"
        row = owner.execute("INSERT INTO tenants (slug, name) VALUES ('blank', '   ') RETURNING name").fetchone()
        assert row["name"] == "blank"
        row = owner.execute("INSERT INTO tenants (slug, name) VALUES ('padded', '  Padded Co ') RETURNING name").fetchone()
        assert row["name"] == "Padded Co"
        with pytest.raises(psycopg.errors.CheckViolation):
            owner.execute("INSERT INTO tenants (slug, name) VALUES ('long', %s)", ("x" * 201,))


def test_runtime_role_renames_only_the_current_tenant(two_tenants: SeededTenants, database_url: str) -> None:
    with get_connection(database_url) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE tenants SET name = 'hijack'")
        # No tenant set: the function updates nothing.
        assert conn.execute("SELECT * FROM tenant_set_name('nobody')").fetchall() == []
        with tenant_tx(conn, two_tenants.a):
            row = rename_current_tenant(conn, "  Alpha Inspections ")
        assert row["slug"] == "tenant-a" and row["name"] == "Alpha Inspections"
        # The runtime role sees no tenant row outside its tenant (core/0015): read via lookups.
        assert conn.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"] == 0
        names = {slug: get_tenant_by_slug(conn, slug)["name"] for slug in ("tenant-a", "tenant-b")}
    assert names["tenant-a"] == "Alpha Inspections"
    assert names["tenant-b"] == "Tenant B"
    with pytest.raises(ValueError):
        rename_current_tenant(None, " ")  # type: ignore[arg-type]


def test_tenant_set_name_is_not_executable_by_public(empty_database: ThrowAwayDatabase, database_url: str) -> None:
    with get_connection(empty_database.admin_url) as admin:
        row = admin.execute(
            "SELECT has_function_privilege('public', 'tenant_set_name(text)', 'EXECUTE') AS public_exec"
        ).fetchone()
    assert row["public_exec"] is False


# --- CLI ------------------------------------------------------------------------------------------


def test_cli_creates_without_name_and_renames(
    empty_database: ThrowAwayDatabase, database_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert tenants_cli(["create", "acme"]) == 0
    assert tenants_cli(["rename", "acme", "--name", "Acme Inspections"]) == 0
    assert "Acme Inspections" in capsys.readouterr().out
    assert tenants_cli(["rename", "acme", "--name", "  "]) == 1
    assert tenants_cli(["rename", "missing", "--name", "X"]) == 1
    capsys.readouterr()
    assert tenants_cli(["list"]) == 0
    assert "Acme Inspections" in capsys.readouterr().out
    # The runtime role cannot rename through the CLI (registry is read-only for it).
    assert tenants_cli(["--database-url", database_url, "rename", "acme", "--name", "Evil"]) == 1


# --- API ------------------------------------------------------------------------------------------


def test_me_lists_available_tenants_with_names(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    single = client.get("/api/v1/me", headers=_auth(oidc_provider, sub="alice", tid="org-a"))
    several = client.get("/api/v1/me", headers=_auth(oidc_provider, **BOTH))
    none = client.get("/api/v1/me", headers=_auth(oidc_provider, sub="eve", tid="org-unknown"))

    assert single.json()["available_tenants"] == [{"slug": "tenant-a", "name": "Tenant A"}]
    assert several.json()["available_tenants"] == [
        {"slug": "tenant-a", "name": "Tenant A"},
        {"slug": "tenant-b", "name": "Tenant B"},
    ]
    assert none.status_code == 200 and none.json()["available_tenants"] == []
    assert single.json()["sub"] == "alice"  # identity fields unchanged


def test_me_access_and_selection_error_carry_names(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    unselected = client.get("/api/v1/me/access", headers=_auth(oidc_provider, **BOTH))
    assert unselected.status_code == 400
    detail = unselected.json()["detail"]
    assert detail["tenants"] == ["tenant-a", "tenant-b"]  # backwards compatible
    assert detail["available_tenants"] == [
        {"slug": "tenant-a", "name": "Tenant A"},
        {"slug": "tenant-b", "name": "Tenant B"},
    ]

    access = client.get("/api/v1/me/access", headers={**_auth(oidc_provider, **BOTH), "X-Tenant": "tenant-b"}).json()
    assert access["tenant"]["slug"] == "tenant-b" and access["tenant"]["name"] == "Tenant B"
    assert [t["slug"] for t in access["available_tenants"]] == ["tenant-a", "tenant-b"]


def test_tenant_admin_renames_own_tenant_and_it_is_audited(
    client: TestClient, oidc_provider: FakeOIDCProvider
) -> None:
    admin_a = _auth(oidc_provider, sub="alice", tid="org-a", roles=[ADMIN_ROLE])
    assert client.get("/api/v1/admin/tenant", headers=admin_a).json()["name"] == "Tenant A"

    renamed = client.patch("/api/v1/admin/tenant", json={"name": "  Alpha  "}, headers=admin_a)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["slug"] == "tenant-a" and renamed.json()["name"] == "Alpha"

    me = client.get("/api/v1/me", headers=_auth(oidc_provider, **BOTH)).json()
    assert me["available_tenants"] == [{"slug": "tenant-a", "name": "Alpha"}, {"slug": "tenant-b", "name": "Tenant B"}]
    events = client.get(
        "/api/v1/admin/audit-events", params={"action": "tenant.manage_settings"}, headers=admin_a
    ).json()
    assert events[0]["resource"] == "tenant:tenant-a"
    assert events[0]["details"] == {"change": "rename", "before": "Tenant A", "after": "Alpha"}
    # Tenant B's admin sees neither the rename nor its audit event.
    admin_b = _auth(oidc_provider, sub="bob", tid="org-b", roles=[ADMIN_ROLE])
    assert client.get("/api/v1/admin/tenant", headers=admin_b).json()["name"] == "Tenant B"
    assert client.get(
        "/api/v1/admin/audit-events", params={"action": "tenant.manage_settings"}, headers=admin_b
    ).json() == []


def test_rename_requires_manage_settings_and_a_valid_name(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    member = _auth(oidc_provider, sub="mia", tid="org-a", roles=[CREATOR_ROLE])
    admin = _auth(oidc_provider, sub="alice", tid="org-a", roles=[ADMIN_ROLE])

    assert client.patch("/api/v1/admin/tenant", json={"name": "Mine"}, headers=member).status_code == 403
    assert client.get("/api/v1/admin/tenant", headers=member).status_code == 403
    for name in ("", "   ", "x" * 201):
        assert client.patch("/api/v1/admin/tenant", json={"name": name}, headers=admin).status_code == 422, name
    # X-Tenant cannot redirect the rename to a tenant the token does not assert.
    spoofed = client.patch(
        "/api/v1/admin/tenant", json={"name": "Hijacked"}, headers={**admin, "X-Tenant": "tenant-b"}
    )
    assert spoofed.status_code == 403
    bob = _auth(oidc_provider, sub="bob", tid="org-b", roles=[ADMIN_ROLE])
    assert client.get("/api/v1/admin/tenant", headers=bob).json()["name"] == "Tenant B"
