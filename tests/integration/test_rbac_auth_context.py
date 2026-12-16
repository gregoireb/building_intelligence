"""Auth context and requirement dependencies (ADR 0002, plan step 10).

A small FastAPI app exercises `require_tenant_member`, `require_permission` and
`require_project_permission` with tokens of the fake issuer; tenant roles come from
`tenant_role_mappings` (seeded by the `two_tenants` fixture) or from memberships set directly.
"""

from __future__ import annotations

import uuid
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from backend.api.authorization import (
    AuthContext,
    ProjectAccess,
    require_permission,
    require_project_permission,
    require_tenant_member,
)
from backend.api.dependencies import RequestConnection
from backend.core.config import settings
from backend.core.rbac import ProjectRole, TenantRole
from backend.db.database import create_project, get_connection
from backend.db.memberships import (
    LastTenantAdminError,
    add_project_member,
    get_tenant_membership,
    remove_tenant_member,
    update_tenant_membership,
    upsert_role_mapping,
)
from backend.db.tenancy import TenantContext, tenant_tx
from backend.tenants import main as tenants_cli
from tests.conftest import (
    ADMIN_ROLE,
    AUDITOR_ROLE,
    CREATOR_ROLE,
    TEST_OIDC_ISSUER,
    FakeOIDCProvider,
    SeededTenants,
    ThrowAwayDatabase,
)

probe = FastAPI()


def _summary(auth: AuthContext) -> dict:
    return {
        "user_id": str(auth.user_id),
        "tenant_role": auth.tenant_role.value,
        "can_create_projects": auth.can_create_projects,
        "managed_by": auth.managed_by,
    }


@probe.get("/member")
def _member(auth: Annotated[AuthContext, Depends(require_tenant_member())]) -> dict:
    return _summary(auth)


@probe.get("/create")
def _create(auth: Annotated[AuthContext, Depends(require_permission("projects.create"))]) -> dict:
    return _summary(auth)


@probe.get("/projects/{project_id}")
def _read(access: Annotated[ProjectAccess, Depends(require_project_permission("files.read"))]) -> dict:
    return {"project_role": access.project_role.value if access.project_role else None}


@probe.delete("/projects/{project_id}/files/{owner}")
def _delete(
    owner: uuid.UUID,
    access: Annotated[ProjectAccess, Depends(require_project_permission("files.delete"))],
    conn: RequestConnection,
) -> dict:
    access.require(conn, "files.delete", owner_id=owner)
    return {"deleted": True}


@pytest.fixture()
def client(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider):
    with TestClient(probe) as test_client:
        yield test_client


def _auth(provider: FakeOIDCProvider, sub: str, tid: str = "org-a", **claims) -> dict[str, str]:  # noqa: ANN003
    return {"Authorization": f"Bearer {provider.token(sub=sub, tid=tid, **claims)}"}


def _me(client: TestClient, headers: dict) -> dict:
    response = client.get("/member", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _ctx(tenant: TenantContext, user_id: str | uuid.UUID | None = None) -> TenantContext:
    return TenantContext(tenant.tenant_id, tenant.slug, uuid.UUID(str(user_id)) if user_id else None)


def test_first_request_creates_a_plain_membership(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    me = _me(client, _auth(oidc_provider, "newcomer"))
    assert me["tenant_role"] == "member" and me["can_create_projects"] is False
    assert client.get("/create", headers=_auth(oidc_provider, "newcomer")).status_code == 403


def test_idp_mappings_set_the_tenant_role_and_follow_the_token(
    client: TestClient, oidc_provider: FakeOIDCProvider
) -> None:
    assert _me(client, _auth(oidc_provider, "ada", roles=[ADMIN_ROLE]))["tenant_role"] == "tenant_admin"
    # Strongest role wins; groups count as well as roles.
    both = _me(client, _auth(oidc_provider, "ada", roles=[AUDITOR_ROLE], groups=[ADMIN_ROLE]))
    assert both["tenant_role"] == "tenant_admin" and both["managed_by"] == "idp"
    # The token no longer carries the group: back to member on the next request.
    assert _me(client, _auth(oidc_provider, "ada"))["tenant_role"] == "member"
    creator = _me(client, _auth(oidc_provider, "cid", roles=[CREATOR_ROLE]))
    assert creator["tenant_role"] == "member" and creator["can_create_projects"] is True
    assert client.get("/create", headers=_auth(oidc_provider, "cid", roles=[CREATOR_ROLE])).status_code == 200
    # Mappings are per tenant: the same claim value means nothing in a tenant without the mapping.
    assert _me(client, _auth(oidc_provider, "ada", tid="org-b", roles=["unmapped"]))["tenant_role"] == "member"


def test_app_managed_roles_are_kept_without_a_matching_mapping(
    client: TestClient, oidc_provider: FakeOIDCProvider, two_tenants: SeededTenants, database_url: str
) -> None:
    user_id = _me(client, _auth(oidc_provider, "bea"))["user_id"]
    with get_connection(database_url) as conn, tenant_tx(conn, two_tenants.a):
        update_tenant_membership(conn, uuid.UUID(user_id), tenant_role=TenantRole.AUDITOR)
    me = _me(client, _auth(oidc_provider, "bea", roles=["something-else"]))
    assert (me["tenant_role"], me["managed_by"]) == ("auditor", "app")
    # A matching mapping overrides it: the IdP is authoritative when it asserts a role.
    me = _me(client, _auth(oidc_provider, "bea", roles=[CREATOR_ROLE]))
    assert (me["tenant_role"], me["managed_by"]) == ("member", "idp")


def test_disabled_membership_is_refused_whatever_the_token_says(
    client: TestClient, oidc_provider: FakeOIDCProvider, two_tenants: SeededTenants, database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = _auth(oidc_provider, "dan", roles=[ADMIN_ROLE])
    user_id = _me(client, headers)["user_id"]
    _me(client, _auth(oidc_provider, "other-admin", roles=[ADMIN_ROLE]))
    with get_connection(database_url) as conn, tenant_tx(conn, two_tenants.a):
        update_tenant_membership(conn, uuid.UUID(user_id), status="disabled")
    for mode in ("enforce", "log", "off"):
        monkeypatch.setattr(settings, "AUTH_ENFORCEMENT", mode)
        response = client.get("/member", headers=headers)
        assert response.status_code == 403 and "disabled" in response.text, mode


def test_project_visibility_and_permissions(
    client: TestClient, oidc_provider: FakeOIDCProvider, two_tenants: SeededTenants, database_url: str
) -> None:
    admin = _auth(oidc_provider, "admin", roles=[ADMIN_ROLE])
    auditor = _auth(oidc_provider, "audrey", roles=[AUDITOR_ROLE])
    inspector, outsider = _auth(oidc_provider, "ivan"), _auth(oidc_provider, "otto")
    admin_id = _me(client, admin)["user_id"]
    ivan_id = _me(client, inspector)["user_id"]
    _me(client, outsider)
    with get_connection(database_url) as conn, tenant_tx(conn, _ctx(two_tenants.a, admin_id)):
        project = create_project(conn, name="Visible to some")
        add_project_member(conn, project, uuid.UUID(ivan_id), ProjectRole.INSPECTOR)

    assert client.get(f"/projects/{project}", headers=admin).json() == {"project_role": None}
    assert client.get(f"/projects/{project}", headers=auditor).status_code == 200
    assert client.get(f"/projects/{project}", headers=inspector).json() == {"project_role": "inspector"}
    hidden = client.get(f"/projects/{project}", headers=outsider)
    missing = client.get("/projects/999999", headers=outsider)
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()  # existence is not revealed
    # Another tenant's admin does not see it either (RLS).
    other_admin = _auth(oidc_provider, "admin", tid="org-b", roles=[ADMIN_ROLE])
    assert client.get(f"/projects/{project}", headers=other_admin).status_code == 404

    # Visible but not permitted -> 403; :own grants resolved against the resource owner.
    assert client.delete(f"/projects/{project}/files/{ivan_id}", headers=auditor).status_code == 403
    assert client.delete(f"/projects/{project}/files/{ivan_id}", headers=inspector).status_code == 200
    assert client.delete(f"/projects/{project}/files/{admin_id}", headers=inspector).status_code == 403
    assert client.delete(f"/projects/{project}/files/{ivan_id}", headers=admin).status_code == 200


@pytest.mark.parametrize("mode", ["log", "off"])
def test_enforcement_modes_let_denied_requests_through(
    client: TestClient, oidc_provider: FakeOIDCProvider, two_tenants: SeededTenants, database_url: str,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str,
) -> None:
    admin_id = _me(client, _auth(oidc_provider, "admin", roles=[ADMIN_ROLE]))["user_id"]
    outsider = _auth(oidc_provider, "otto")
    _me(client, outsider)
    with get_connection(database_url) as conn, tenant_tx(conn, _ctx(two_tenants.a, admin_id)):
        project = create_project(conn, name="P")
    monkeypatch.setattr(settings, "AUTH_ENFORCEMENT", mode)
    caplog.clear()
    assert client.get("/create", headers=outsider).status_code == 200
    assert client.get(f"/projects/{project}", headers=outsider).status_code == 200
    assert client.delete(f"/projects/{project}/files/{admin_id}", headers=outsider).status_code == 200
    assert client.get("/projects/999999", headers=outsider).status_code == 404  # missing stays missing
    logged = [r for r in caplog.records if "would deny" in r.getMessage()]
    assert len(logged) == (4 if mode == "log" else 0)  # the delete: not visible + not owner


# --- dev mode -----------------------------------------------------------------------------------


@pytest.fixture()
def dev_client(database_url: str):
    assert settings.AUTH_ENABLED is False
    with TestClient(probe) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("roles", "expected", "can_create"),
    [
        (["tenant_admin"], "tenant_admin", True),
        (["auditor", "member"], "auditor", False),
        (["inspector"], "member", True),
        ([], "member", True),
    ],
)
def test_dev_mode_takes_the_tenant_role_from_auth_dev_roles(
    dev_client: TestClient, monkeypatch: pytest.MonkeyPatch, roles: list[str], expected: str, can_create: bool
) -> None:
    monkeypatch.setattr(settings, "AUTH_DEV_ROLES", roles)
    me = _me(dev_client, {})
    assert (me["tenant_role"], me["can_create_projects"]) == (expected, can_create)


# --- membership rules ---------------------------------------------------------------------------


def test_last_tenant_admin_cannot_be_demoted_disabled_or_removed(
    client: TestClient, oidc_provider: FakeOIDCProvider, two_tenants: SeededTenants, database_url: str
) -> None:
    first = uuid.UUID(_me(client, _auth(oidc_provider, "first"))["user_id"])
    second = uuid.UUID(_me(client, _auth(oidc_provider, "second"))["user_id"])
    with get_connection(database_url) as conn, tenant_tx(conn, two_tenants.a):
        update_tenant_membership(conn, first, tenant_role=TenantRole.TENANT_ADMIN)
        for change in (
            lambda: update_tenant_membership(conn, first, tenant_role=TenantRole.MEMBER),
            lambda: update_tenant_membership(conn, first, status="disabled"),
            lambda: remove_tenant_member(conn, first),
        ):
            with pytest.raises(LastTenantAdminError):
                change()
        update_tenant_membership(conn, second, tenant_role=TenantRole.TENANT_ADMIN)
        update_tenant_membership(conn, first, tenant_role=TenantRole.MEMBER)
        assert get_tenant_membership(conn, first)["tenant_role"] == "member"
        with pytest.raises(LastTenantAdminError):
            remove_tenant_member(conn, second)


def test_role_mapping_rejects_unknown_roles(connection, two_tenants: SeededTenants) -> None:  # noqa: ANN001
    with tenant_tx(connection, two_tenants.a), pytest.raises(ValueError):
        upsert_role_mapping(connection, "group", "superuser")


# --- CLI bootstrap ------------------------------------------------------------------------------


def test_cli_bootstraps_the_first_tenant_admin(
    empty_database: ThrowAwayDatabase, client: TestClient, oidc_provider: FakeOIDCProvider,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # By sub, before the user ever signed in.
    assert tenants_cli(["add-member", "tenant-a", "--sub", "root", "--issuer", TEST_OIDC_ISSUER, "--role", "tenant_admin"]) == 0
    me = _me(client, _auth(oidc_provider, "root"))
    assert (me["tenant_role"], me["managed_by"]) == ("tenant_admin", "app")
    # By email, after a first sign-in.
    _me(client, _auth(oidc_provider, "eve", email="Eve@Example.com"))
    assert tenants_cli(["add-member", "tenant-a", "--email", "eve@example.com", "--role", "auditor"]) == 0
    assert _me(client, _auth(oidc_provider, "eve", email="Eve@Example.com"))["tenant_role"] == "auditor"
    assert tenants_cli(["add-member", "tenant-a", "--email", "nobody@example.com", "--role", "auditor"]) == 1
    assert tenants_cli(["map-role", "tenant-a", "--idp-value", "ops", "--role", "tenant_admin"]) == 0
    assert _me(client, _auth(oidc_provider, "opsy", groups=["ops"]))["tenant_role"] == "tenant_admin"
    capsys.readouterr()
    assert tenants_cli(["members", "tenant-a"]) == 0
    listing = capsys.readouterr().out
    assert "tenant_admin" in listing and "auditor" in listing
    assert tenants_cli(["add-member", "missing", "--sub", "x", "--issuer", TEST_OIDC_ISSUER, "--role", "member"]) == 1
