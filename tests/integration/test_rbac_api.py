"""Role-based access control on the API (ADR 0002, plan steps 11-12).

- "No unguarded route": every /api/v1 route declares exactly one requirement dependency.
- Role x endpoint matrix: for each role, every route is called and the status must match what
  the route's declared permission and `backend.core.rbac` predict (2xx/3xx, 403 or 404).
- Behaviour: project list filtering, creator becomes project manager, per-user chat threads,
  :own file deletion, agent tool filtering, separation of duties.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend.api.authorization import RbacRequirement, load_project_access, requirement_of
from backend.core import rbac
from backend.core.config import settings
from backend.core.rbac import ProjectRole, TenantRole
from backend.db.database import create_chunk, get_connection
from backend.db.memberships import add_project_member
from backend.db.tenancy import TenantContext, tenant_tx
from backend.main import app
from backend.rag import chain as chain_module
from tests.conftest import ADMIN_ROLE, AUDITOR_ROLE, FakeOIDCProvider, SeededTenants

PDF_BYTES = b"%PDF-1.4\n% rbac test\n"
PUBLIC_ROUTES = {"/health"}
IDENTITY_ONLY_ROUTES = {"/api/v1/me"}


# --------------------------------------------------------------------------- route registry


def _requirements(dependant: Dependant) -> list[RbacRequirement]:
    found = []
    for dep in dependant.dependencies:
        marker = requirement_of(dep.call) if dep.call is not None else None
        if marker is not None:
            found.append(marker)
        found.extend(_requirements(dep))
    return found


def _api_routes() -> list[APIRoute]:
    return [r for r in app.routes if isinstance(r, APIRoute)]


def _endpoints() -> list[tuple[str, str, RbacRequirement]]:
    endpoints = []
    for route in _api_routes():
        if route.path.startswith("/api/v1"):
            (requirement,) = _requirements(route.dependant)
            endpoints.extend((method, route.path, requirement) for method in sorted(route.methods))
    return endpoints


def test_no_unguarded_route() -> None:
    """Every /api/v1 route declares exactly one RBAC requirement; only /health is public."""
    problems = []
    for route in _api_routes():
        requirements = _requirements(route.dependant)
        if not route.path.startswith("/api/v1"):
            if route.path not in PUBLIC_ROUTES:
                problems.append(f"{route.path}: outside /api/v1 and not allow-listed")
            continue
        if len(requirements) != 1:
            problems.append(f"{sorted(route.methods)} {route.path}: {len(requirements)} requirement(s)")
            continue
        requirement = requirements[0]
        if requirement.scope == "identity" and route.path not in IDENTITY_ONLY_ROUTES:
            problems.append(f"{route.path}: identity-only requirement (no tenant, no permission)")
        if requirement.scope == "project" and "{project_id}" not in route.path:
            problems.append(f"{route.path}: project permission without {{project_id}}")
        if "{project_id}" in route.path and requirement.scope != "project":
            problems.append(f"{route.path}: project route guarded by a {requirement.scope} requirement")
        for permission in requirement.permissions:
            if permission not in rbac.ALL_PERMISSIONS:
                problems.append(f"{route.path}: unknown permission {permission}")
    assert problems == []


def test_registry_covers_the_main_routes() -> None:
    declared = {(method, path): req.permissions for method, path, req in _endpoints()}
    assert declared[("DELETE", "/api/v1/projects/{project_id}")] == ("projects.delete",)
    assert declared[("POST", "/api/v1/projects")] == ("projects.create",)
    assert declared[("POST", "/api/v1/projects/{project_id}/files")] == ("files.upload",)
    assert declared[("DELETE", "/api/v1/projects/{project_id}/chat")] == ("chat.clear_own",)


# --------------------------------------------------------------------------- world

ROLES = ["tenant_admin", "auditor", "member", "project_manager", "inspector", "reviewer", "viewer"]


def _headers(provider: FakeOIDCProvider, sub: str, roles: list[str] | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {provider.token(sub=sub, tid='org-a', roles=roles or [])}"}


class World:
    def __init__(self, client: TestClient, provider: FakeOIDCProvider, tenants: SeededTenants, database_url: str):
        self.client, self.provider, self.tenants, self.database_url = client, provider, tenants, database_url
        self.admin = _headers(provider, "admin", [ADMIN_ROLE])
        self.admin_id = self.user_id(self.admin)
        self.pam = _headers(provider, "pam")
        self.pam_id = self.user_id(self.pam)
        self.project = client.post("/api/v1/projects", json={"name": "RBAC"}, headers=self.admin).json()["id"]
        self.grant(self.pam_id, ProjectRole.PROJECT_MANAGER)
        self.pam_file = self.upload(self.pam).json()["id"]
        with get_connection(database_url) as conn, tenant_tx(conn, tenants.a):
            create_chunk(
                conn, self.project, None, "api", "Cadastre",
                metadata={"cadastral_reference": "C-1", "parcel_geometry": [[[6.1, 49.6], [6.2, 49.6], [6.1, 49.7]]]},
            )

    def user_id(self, headers: dict[str, str]) -> str:
        response = self.client.get("/api/v1/me/access", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["user_id"]

    def grant(self, user_id: str, role: ProjectRole, project: int | None = None) -> None:
        ctx = TenantContext(self.tenants.a.tenant_id, self.tenants.a.slug, uuid.UUID(self.admin_id))
        with get_connection(self.database_url) as conn, tenant_tx(conn, ctx):
            add_project_member(conn, project or self.project, uuid.UUID(user_id), role)

    def upload(self, headers: dict[str, str], project: int | None = None):  # noqa: ANN201
        return self.client.post(
            f"/api/v1/projects/{project or self.project}/files",
            files={"uploaded_file": ("report.pdf", PDF_BYTES, "application/pdf")},
            headers=headers,
        )

    def subject(self, role: str) -> tuple[dict[str, str], str]:
        """Headers and user id of a fresh user holding `role`."""
        idp_roles = {"tenant_admin": [ADMIN_ROLE], "auditor": [AUDITOR_ROLE]}.get(role, [])
        headers = _headers(self.provider, f"subject-{role}", idp_roles)
        user_id = self.user_id(headers)
        if role in {r.value for r in ProjectRole}:
            self.grant(user_id, ProjectRole(role))
        return headers, user_id


@pytest.fixture()
def world(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider, monkeypatch):  # noqa: ANN001
    calls: list[dict[str, Any]] = []

    def _fake_chat(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"route": "vector_search", "response": "ok", "sources": []}

    async def _no_ingestion(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("backend.api.routes.chat.run_chat_graph", _fake_chat)
    monkeypatch.setattr("backend.api.routes.files._run_ingestion_task", _no_ingestion)
    monkeypatch.setattr("backend.api.routes.projects.ingest_project_address", lambda **_kw: {"status": "skipped"})
    with TestClient(app) as client:
        w = World(client, oidc_provider, two_tenants, database_url)
        w.chat_calls = calls
        yield w


# --------------------------------------------------------------------------- role x endpoint


def _phase(method: str, path: str) -> int:
    """Order: reads and creations, then member/user removals, then the project deletion."""
    if method != "DELETE":
        return 0
    if path == "/api/v1/projects/{project_id}":
        return 3
    return 1 if "{project_id}" in path else 2


def _fill(path: str, w: World, subject_id: str) -> str:
    values = {"project_id": str(w.project), "file_id": str(w.pam_file), "user_id": w.pam_id}
    return re.sub(r"\{(\w+)\}", lambda m: values[m.group(1)], path)


def _request_kwargs(method: str, path: str, w: World) -> dict[str, Any]:
    if method == "POST" and path == "/api/v1/projects":
        return {"json": {"name": "Created in matrix"}}
    if method == "PATCH" and path == "/api/v1/projects/{project_id}":
        return {"json": {"description": "edited"}}
    if method == "POST" and path.endswith("/files"):
        return {"files": {"uploaded_file": ("matrix.pdf", PDF_BYTES, "application/pdf")}}
    if method == "POST" and path.endswith("/chat"):
        return {"json": {"question": "Any cracks?"}}
    if method == "POST" and path.endswith("/members"):
        return {"json": {"user_id": w.admin_id, "project_role": "viewer"}}
    if method == "PATCH" and path.endswith("/members/{user_id}"):
        return {"json": {"project_role": "project_manager"}}
    if method == "PATCH" and path == "/api/v1/admin/users/{user_id}":
        return {"json": {"can_create_projects": True}}
    if path == "/api/v1/admin/role-mappings" and method == "POST":
        return {"json": {"idp_value": "matrix-group", "tenant_role": "member"}}
    if path == "/api/v1/admin/role-mappings" and method == "DELETE":
        return {"params": {"idp_value": ADMIN_ROLE + "-unused"}}
    return {}


def _expected(requirement: RbacRequirement, method: str, path: str, role: str, w: World, subject_id: str) -> int | None:
    """None: allowed (any status < 400 expected); else the denial status."""
    tenant_role = TenantRole(role) if role in {r.value for r in TenantRole} else TenantRole.MEMBER
    project_role = ProjectRole(role) if role in {r.value for r in ProjectRole} else None
    if requirement.scope == "identity" or not requirement.permissions:
        return None
    if requirement.scope == "tenant":
        perms = rbac.tenant_permissions(tenant_role)
        return None if any(rbac.has_grant(perms, p) for p in requirement.permissions) else 403
    if not rbac.can_see_project(tenant_role, project_role):
        return 404
    perms = rbac.permissions_for(tenant_role, project_role)
    if not any(rbac.has_grant(perms, p) for p in requirement.permissions):
        return 403
    if (method, path) == ("DELETE", "/api/v1/projects/{project_id}/files/{file_id}"):
        return None if rbac.can(perms, "files.delete", owner_id=w.pam_id, user_id=subject_id) else 403
    return None


@pytest.mark.parametrize("role", ROLES)
def test_role_endpoint_matrix(world: World, role: str) -> None:
    headers, subject_id = world.subject(role)
    results = []
    for method, path, requirement in sorted(_endpoints(), key=lambda e: (_phase(e[0], e[1]), e[1], e[0])):
        response = world.client.request(
            method, _fill(path, world, subject_id), headers=headers, **_request_kwargs(method, path, world)
        )
        expected = _expected(requirement, method, path, role, world, subject_id)
        ok = response.status_code < 400 if expected is None else response.status_code == expected
        if not ok:
            results.append((method, path, expected or "2xx", response.status_code, response.text[:200]))
    assert results == []


# --------------------------------------------------------------------------- behaviour


def test_project_list_is_filtered_by_membership(world: World) -> None:
    client = world.client
    other = client.post("/api/v1/projects", json={"name": "Other"}, headers=world.admin).json()["id"]
    viewer, viewer_id = world.subject("viewer")
    member, _ = world.subject("member")
    auditor, _ = world.subject("auditor")

    def ids(headers: dict[str, str]) -> set[int]:
        return {p["id"] for p in client.get("/api/v1/projects", headers=headers).json()}

    assert ids(world.admin) == ids(auditor) == {world.project, other}
    assert ids(viewer) == {world.project}
    assert ids(member) == set()
    world.grant(viewer_id, ProjectRole.INSPECTOR, other)
    assert ids(viewer) == {world.project, other}  # membership changes apply immediately


def test_creator_becomes_project_manager(world: World, two_tenants: SeededTenants, database_url: str) -> None:
    from backend.db.memberships import update_tenant_membership

    creator, creator_id = world.subject("member")
    assert world.client.post("/api/v1/projects", json={"name": "Nope"}, headers=creator).status_code == 403
    with get_connection(database_url) as conn, tenant_tx(conn, two_tenants.a):
        update_tenant_membership(conn, uuid.UUID(creator_id), can_create_projects=True)
    project = world.client.post("/api/v1/projects", json={"name": "Mine"}, headers=creator).json()["id"]
    access = world.client.get("/api/v1/me/access", headers=creator).json()
    assert access["permissions"] == ["projects.create"]
    (entry,) = access["projects"]
    assert (entry["project_id"], entry["project_role"]) == (project, "project_manager")
    assert "projects.delete" in entry["permissions"]
    assert world.client.delete(f"/api/v1/projects/{project}", headers=creator).status_code == 204


def test_me_access_lists_tenant_wide_projects_for_admins(world: World) -> None:
    access = world.client.get("/api/v1/me/access", headers=world.admin).json()
    assert access["tenant_role"] == "tenant_admin" and access["enforcement"] == "enforce"
    assert {"tenant.manage_users", "audit.read", "projects.create"} <= set(access["permissions"])
    (entry,) = access["projects"]
    assert entry["project_role"] == "project_manager"  # the admin created it
    assert "verification.approve" not in entry["permissions"]


def test_chat_threads_are_per_user(world: World) -> None:
    client, base = world.client, f"/api/v1/projects/{world.project}/chat"
    inspector, inspector_id = world.subject("inspector")
    viewer, viewer_id = world.subject("viewer")
    reviewer, _ = world.subject("reviewer")
    auditor, _ = world.subject("auditor")
    for headers, question in ((inspector, "inspector question"), (viewer, "viewer question")):
        assert client.post(base, json={"question": question}, headers=headers).status_code == 200

    own = client.get(base, headers=viewer).json()
    assert [m["content"] for m in own] == ["viewer question", "ok"]
    assert {m["user_id"] for m in own} == {viewer_id}
    assert client.get(base, params={"scope": "all"}, headers=viewer).status_code == 403
    every = client.get(base, params={"scope": "all"}, headers=reviewer).json()
    assert {m["user_id"] for m in every} == {inspector_id, viewer_id}
    # Auditors read every thread by default (they have no own thread), and cannot ask.
    assert len(client.get(base, headers=auditor).json()) == 4
    assert client.get(f"{base}/export", headers=auditor).json()["messages"][0]["content"] == "inspector question"
    assert client.post(base, json={"question": "?"}, headers=auditor).status_code == 403

    assert client.delete(base, headers=viewer).status_code == 204
    assert client.get(base, headers=viewer).json() == []
    assert len(client.get(base, params={"scope": "all"}, headers=reviewer).json()) == 2


def test_inspector_deletes_only_own_files(world: World) -> None:
    inspector, inspector_id = world.subject("inspector")
    own = world.upload(inspector).json()
    assert own["uploaded_by"] == inspector_id
    base = f"/api/v1/projects/{world.project}/files"
    assert world.client.delete(f"{base}/{world.pam_file}", headers=inspector).status_code == 403
    assert world.client.delete(f"{base}/{own['id']}", headers=inspector).status_code == 204
    assert world.client.delete(f"{base}/{world.pam_file}", headers=world.pam).status_code == 204


def test_chat_route_passes_permissions_to_the_agent(world: World) -> None:
    viewer, _ = world.subject("viewer")
    world.client.post(f"/api/v1/projects/{world.project}/chat", json={"question": "?"}, headers=viewer)
    (call,) = world.chat_calls
    assert call["permissions"] == rbac.permissions_for(TenantRole.MEMBER, ProjectRole.VIEWER)


def test_agent_tools_follow_permissions(world: World, two_tenants: SeededTenants, database_url: str) -> None:
    with get_connection(database_url) as conn:
        def names(perms: frozenset[str] | None) -> list[str]:
            return [t.name for t in chain_module._build_tools(conn, two_tenants.a, world.project, perms)]

        assert names(None) == ["vector_search", "sql_query", "carbon_summary"]
        assert names(rbac.permissions_for(TenantRole.MEMBER, ProjectRole.VIEWER)) == [
            "vector_search", "sql_query", "carbon_summary"
        ]
        assert names(frozenset({"chat.ask"})) == ["vector_search", "sql_query"]
        assert names(rbac.permissions_for(TenantRole.AUDITOR)) == []


@pytest.mark.parametrize("mode", ["log", "off"])
def test_non_enforcing_modes_keep_the_previous_behaviour(world: World, monkeypatch, mode: str) -> None:  # noqa: ANN001
    member, _ = world.subject("member")
    monkeypatch.setattr(settings, "AUTH_ENFORCEMENT", mode)
    assert world.client.get(f"/api/v1/projects/{world.project}", headers=member).status_code == 200
    assert {p["id"] for p in world.client.get("/api/v1/projects", headers=member).json()} == {world.project}
    assert world.client.delete(f"/api/v1/projects/{world.project}/files/{world.pam_file}", headers=member).status_code == 204


# --------------------------------------------------------------------------- separation of duties


def _access(world: World, role: str, two_tenants: SeededTenants, database_url: str, conn):  # noqa: ANN001, ANN202
    from backend.api.authorization import AuthContext

    headers, user_id = world.subject(role)
    info = world.client.get("/api/v1/me/access", headers=headers).json()
    tenant_role = TenantRole(info["tenant_role"])
    auth = AuthContext(
        tenant=TenantContext(two_tenants.a.tenant_id, two_tenants.a.slug, uuid.UUID(user_id)),
        user_id=uuid.UUID(user_id),
        tenant_role=tenant_role,
        permissions=rbac.tenant_permissions(tenant_role),
    )
    return load_project_access(conn, auth, world.project)


@pytest.mark.parametrize("enforcement", ["enforce", "log", "off"])
def test_sign_off_hook_enforces_separation_of_duties(
    world: World, two_tenants: SeededTenants, database_url: str, monkeypatch, enforcement: str  # noqa: ANN001
) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "AUTH_ENFORCEMENT", enforcement)  # sign-off checks ignore the mode
    with get_connection(database_url) as conn:
        reviewer = _access(world, "reviewer", two_tenants, database_url, conn)
        admin = _access(world, "tenant_admin", two_tenants, database_url, conn)
        sign_off: Callable[..., None] = lambda access, authors: access.require_sign_off(  # noqa: E731
            conn, "verification.approve", author_ids=authors, resource="project:1/finding:1"
        )
        sign_off(reviewer, [world.pam_id])  # someone else's work: allowed
        with pytest.raises(HTTPException) as own:
            sign_off(reviewer, [world.pam_id, reviewer.user_id])
        assert own.value.status_code == 403 and "own work" in own.value.detail
        with pytest.raises(HTTPException) as no_role:
            sign_off(admin, [world.pam_id])
        assert "reviewer role" in no_role.value.detail
