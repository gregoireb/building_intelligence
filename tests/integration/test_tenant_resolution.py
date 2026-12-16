"""Tenant resolution from the token, X-Tenant selection, JIT users, dev mode, tenant CLI (plan step 6)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.api.dependencies import get_current_user
from backend.core.auth import DEV_ISSUER
from backend.core.config import settings
from backend.db.bootstrap import prepare_database
from backend.db.database import get_connection
from backend.db.tenancy import set_tenant_status
from backend.main import app
from backend.tenants import main as tenants_cli
from tests.conftest import ADMIN_ROLE, CREATOR_ROLE, TEST_OIDC_ISSUER, FakeOIDCProvider, SeededTenants, ThrowAwayDatabase


@pytest.fixture()
def client(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider):
    with TestClient(app) as test_client:
        yield test_client


def _auth(provider: FakeOIDCProvider, **claims) -> dict[str, str]:  # noqa: ANN003
    # Members allowed to create projects (and who see the projects they create).
    claims.setdefault("roles", [CREATOR_ROLE])
    return {"Authorization": f"Bearer {provider.token(**claims)}"}


def _project_names(client: TestClient, headers: dict[str, str]) -> set[str]:
    response = client.get("/api/v1/projects", headers=headers)
    assert response.status_code == 200, response.text
    return {item["name"] for item in response.json()}


def test_token_tenant_claim_selects_the_mapped_tenant(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    alice = _auth(oidc_provider, sub="alice", tid="org-a")
    bob = _auth(oidc_provider, sub="bob", tid="org-b")

    assert client.post("/api/v1/projects", json={"name": "A1"}, headers=alice).status_code == 201
    assert client.post("/api/v1/projects", json={"name": "B1"}, headers=bob).status_code == 201

    assert _project_names(client, alice) == {"A1"}
    assert _project_names(client, bob) == {"B1"}


def test_several_asserted_tenants_require_a_selection(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    # Tenant admin: sees every project of the selected tenant.
    both = {"sub": "carol", "organization": {"org-a": {}, "org-b": {}}, "roles": [ADMIN_ROLE]}

    response = client.get("/api/v1/projects", headers=_auth(oidc_provider, **both))
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "tenant_selection_required"
    assert response.json()["detail"]["tenants"] == ["tenant-a", "tenant-b"]

    client.post("/api/v1/projects", json={"name": "B only"}, headers={**_auth(oidc_provider, sub="bob", tid="org-b")})
    selected = {**_auth(oidc_provider, **both), "X-Tenant": "tenant-b"}
    assert _project_names(client, selected) == {"B only"}


@pytest.mark.parametrize(
    ("claims", "header"),
    [
        ({"tid": "org-a"}, "tenant-b"),  # header names a tenant the token does not assert
        ({"tid": "org-a"}, "default"),  # existing tenant, not asserted
        ({"tid": "org-a"}, "no-such-tenant"),
        ({"tid": "org-a"}, "../tenant-a"),
        ({"tid": "org-unknown"}, None),  # unmapped external id
        ({}, None),  # no tenant claim at all
        ({"organization": ["org-x", "org-y"]}, None),
    ],
)
def test_unknown_or_unasserted_tenant_is_forbidden(
    client: TestClient, oidc_provider: FakeOIDCProvider, claims: dict, header: str | None
) -> None:
    headers = _auth(oidc_provider, sub="mallory", **claims)
    if header is not None:
        headers["X-Tenant"] = header

    for method, path in (("GET", "/api/v1/projects"), ("POST", "/api/v1/projects")):
        response = client.request(method, path, headers=headers, json={"name": "x"})
        assert response.status_code == 403, (method, path, response.text)


def test_issuer_must_match_the_identity_mapping(
    client: TestClient, oidc_provider: FakeOIDCProvider, empty_database: ThrowAwayDatabase
) -> None:
    """The same external id under another issuer maps to nothing."""
    with get_connection(empty_database.owner_url) as owner:
        owner.execute("UPDATE tenant_identities SET issuer = 'https://other-idp.test' WHERE external_id = 'org-a'")
    assert client.get("/api/v1/projects", headers=_auth(oidc_provider, tid="org-a")).status_code == 403


def test_suspended_tenant_is_forbidden(
    client: TestClient, oidc_provider: FakeOIDCProvider, empty_database: ThrowAwayDatabase
) -> None:
    alice = _auth(oidc_provider, sub="alice", tid="org-a")
    assert client.get("/api/v1/projects", headers=alice).status_code == 200
    with get_connection(empty_database.owner_url) as owner:
        set_tenant_status(owner, "tenant-a", "suspended")
    assert client.get("/api/v1/projects", headers=alice).status_code == 403


def test_users_are_provisioned_on_first_request(
    client: TestClient, oidc_provider: FakeOIDCProvider, database_url: str
) -> None:
    for email in ("ada@example.com", "ada@example.com", "ada.new@example.com"):
        headers = _auth(oidc_provider, sub="ada", tid="org-a", email=email, name="Ada")
        assert client.get("/api/v1/projects", headers=headers).status_code == 200
    client.get("/api/v1/projects", headers=_auth(oidc_provider, sub="bob", tid="org-b"))
    # An unknown tenant still provisions nothing.
    client.get("/api/v1/projects", headers=_auth(oidc_provider, sub="eve", tid="org-unknown"))

    with get_connection(database_url) as conn:
        rows = conn.execute(
            "SELECT i.issuer, i.subject, u.email, u.display_name FROM user_identities i "
            "JOIN users u ON u.id = i.user_id ORDER BY i.subject"
        ).fetchall()
    assert [(r["issuer"], r["subject"], r["email"]) for r in rows] == [
        (TEST_OIDC_ISSUER, "ada", "ada.new@example.com"),
        (TEST_OIDC_ISSUER, "bob", "inspector@example.com"),
    ]


def test_project_and_messages_record_their_author(
    client: TestClient, oidc_provider: FakeOIDCProvider, two_tenants: SeededTenants, database_url: str
) -> None:
    alice = _auth(oidc_provider, sub="alice", tid="org-a")
    project_id = client.post("/api/v1/projects", json={"name": "Authored"}, headers=alice).json()["id"]

    from backend.db.tenancy import tenant_tx

    with get_connection(database_url) as conn, tenant_tx(conn, two_tenants.a):
        row = conn.execute(
            "SELECT i.subject FROM projects p JOIN user_identities i ON i.user_id = p.created_by WHERE p.id = %s",
            (project_id,),
        ).fetchone()
    assert row["subject"] == "alice"


# --- development mode ---------------------------------------------------------------------------


@pytest.fixture()
def dev_client(database_url: str, two_tenants: SeededTenants):
    assert settings.AUTH_ENABLED is False
    with TestClient(app) as test_client:
        yield test_client


def test_dev_mode_uses_the_dev_tenant(dev_client: TestClient, monkeypatch: pytest.MonkeyPatch, database_url: str) -> None:
    assert dev_client.post("/api/v1/projects", json={"name": "Dev default"}).status_code == 201
    assert dev_client.get("/api/v1/projects", headers={"X-Tenant": "default"}).status_code == 200
    assert dev_client.get("/api/v1/projects", headers={"X-Tenant": "tenant-a"}).status_code == 403

    monkeypatch.setattr(settings, "AUTH_DEV_TENANT", "tenant-a")
    assert {p["name"] for p in dev_client.get("/api/v1/projects").json()} == set()
    dev_client.post("/api/v1/projects", json={"name": "Dev A"})
    assert {p["name"] for p in dev_client.get("/api/v1/projects").json()} == {"Dev A"}

    with get_connection(database_url) as conn:
        identity = conn.execute("SELECT issuer, subject FROM user_identities").fetchone()
    assert (identity["issuer"], identity["subject"]) == (DEV_ISSUER, settings.AUTH_DEV_USER_SUB)


def test_dev_mode_is_refused_outside_dev_and_test(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    with pytest.raises(HTTPException) as exc_info:
        get_current_user(None)
    assert exc_info.value.status_code == 503


def test_missing_dev_tenant_fails_startup_unless_migrations_are_applied(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AUTH_DEV_TENANT", "local-dev")
    with pytest.raises(RuntimeError, match="local-dev"):
        prepare_database()

    monkeypatch.setattr(settings, "DB_MIGRATE_ON_STARTUP", "apply")
    prepare_database()  # creates it with the owner role
    with get_connection(database_url) as conn:
        assert conn.execute("SELECT status FROM tenants WHERE slug = 'local-dev'").fetchone()["status"] == "active"


# --- tenant CLI -----------------------------------------------------------------------------------


def test_tenant_cli_onboards_a_tenant(
    empty_database: ThrowAwayDatabase, database_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert tenants_cli(["create", "acme", "--name", "Acme", "--issuer", TEST_OIDC_ISSUER, "--external-id", "acme-org"]) == 0
    assert tenants_cli(["add-identity", "acme", "--issuer", TEST_OIDC_ISSUER, "--external-id", "acme-2"]) == 0
    assert tenants_cli(["create", "acme", "--name", "Again"]) == 1
    assert tenants_cli(["create", "Bad_Slug", "--name", "x"]) == 1
    assert tenants_cli(["suspend", "acme"]) == 0
    capsys.readouterr()
    assert tenants_cli(["list"]) == 0
    listing = capsys.readouterr().out
    assert "acme" in listing and "suspended" in listing and "acme-org" in listing and "acme-2" in listing
    # The runtime role cannot onboard tenants.
    assert tenants_cli(["--database-url", database_url, "create", "evil", "--name", "Evil"]) == 1
    assert "owner role" in capsys.readouterr().err
