"""Cross-tenant API isolation suite, every /api/v1 route (ADR 0001 plan step 20, ticket #178).

Two tenants are seeded through the API with users, projects, files, chat, project members, IdP
role mappings, invitations and audit events. Tenant B's data, its display name and its users'
emails carry a canary string. Then, as tenant A's **tenant admin** (the most privileged tenant
role, so a refusal can only come from isolation, not RBAC):

1. every route is called with tenant B's ids (projects, files, users, invitations, role
   mappings), and A's own project with B's sub-resource ids: 404, never the canary;
2. every route is called with `X-Tenant: tenant-b` (a tenant the token does not assert), with an
   OIDC token and with a local-account token: 403, never the canary;
3. tenant-scoped lists and creations act on tenant A only;
4. afterwards, every tenant-owned row of tenant B (every table with `tenant_id`, audit log
   included), B's registry row and B's stored files are byte-for-byte unchanged.

Routes are enumerated from `app.routes`: a new route without an entry in `ISOLATION_CASES`
fails `test_every_route_declares_an_isolation_case`, so it cannot ship without a case.

The database half: every table with a `tenant_id` column has row-level security enabled and
forced, with a policy (`test_every_tenant_id_table_has_forced_rls`). Agent tools and the
grounded fallback are covered by tests/integration/test_tenant_isolation_api.py.
"""

from __future__ import annotations

import hashlib
import importlib
import re
from dataclasses import dataclass, field
from typing import Any

import psycopg
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend.core.config import settings
from backend.db.database import create_carbon_report, get_connection
from backend.db.tenancy import set_tenant_name, tenant_tx
from backend.main import app
from tests.conftest import ADMIN_ROLE, CREATOR_ROLE, FakeOIDCProvider, LocalAuth, SeededTenants, ThrowAwayDatabase

CANARY = "canary-tenant-b-9f3e2d"
PDF_BYTES = b"%PDF-1.4\n% isolation suite\n"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
PASSWORD = "correct horse battery staple"


# --------------------------------------------------------------------------- declared cases


@dataclass(frozen=True)
class Case:
    """How a route is checked.

    kind:
        project      /projects/{project_id}/...: B's ids -> 404 (and A's project with B's
                     sub-resource ids -> 404).
        tenant_object  a tenant-level object addressed by id (user, invitation, role mapping):
                     B's id -> 404.
        tenant       tenant-scoped list or creation: acts on A only (2xx), no canary.
        identity     no tenant resolution (`/me`): 2xx, only the caller's own tenants.
        pre_login    /api/v1/auth/* (local accounts, before a tenant exists): no canary, no 5xx;
                     tenant isolation of these flows is tested in `covered_by`.
    """

    kind: str
    body: dict[str, Any] = field(default_factory=dict)  # request kwargs (json, files, params)
    covered_by: tuple[str, ...] = ()  # "module::test" references for pre_login routes
    statuses: tuple[int, ...] = ()  # tenant kind: accepted statuses when not just 2xx


def _upload() -> dict[str, Any]:
    return {"files": {"uploaded_file": ("attack.pdf", PDF_BYTES, "application/pdf")}}


# Fake test values, not real emission factors.
FACTOR_CSV = b"material_key,declared_unit,kgco2e_per_unit,data_quality_tier\ntest material,m3,1.5,default\n"


def _factor_csv() -> dict[str, Any]:
    return {"files": {"uploaded_file": ("factors.csv", FACTOR_CSV, "text/csv")}}


LOCAL_AUTH_TESTS = "tests.integration.test_local_auth_api"
SESSION_TESTS = "tests.integration.test_auth_sessions_api"
MFA_TESTS = "tests.integration.test_local_mfa_api"
PASSKEY_TESTS = "tests.integration.test_passkeys_api"
ISOLATION_CASES: dict[tuple[str, str], Case] = {
    ("GET", "/api/v1/me"): Case("identity"),
    ("GET", "/api/v1/me/access"): Case("tenant"),
    # projects
    ("GET", "/api/v1/projects"): Case("tenant"),
    ("POST", "/api/v1/projects"): Case("tenant", {"json": {"name": "A new project"}}),
    ("GET", "/api/v1/projects/{project_id}"): Case("project"),
    ("PATCH", "/api/v1/projects/{project_id}"): Case("project", {"json": {"description": "pwned"}}),
    ("DELETE", "/api/v1/projects/{project_id}"): Case("project"),
    # project members
    ("GET", "/api/v1/projects/{project_id}/members"): Case("project"),
    ("POST", "/api/v1/projects/{project_id}/members"): Case(
        "project", {"json": {"user_id": "{b_member_id}", "project_role": "viewer"}}
    ),
    ("PATCH", "/api/v1/projects/{project_id}/members/{user_id}"): Case("project", {"json": {"project_role": "viewer"}}),
    ("DELETE", "/api/v1/projects/{project_id}/members/{user_id}"): Case("project"),
    # files
    ("POST", "/api/v1/projects/{project_id}/files"): Case("project", _upload()),
    ("GET", "/api/v1/projects/{project_id}/files"): Case("project"),
    ("GET", "/api/v1/projects/{project_id}/files/{file_id}/status"): Case("project"),
    ("DELETE", "/api/v1/projects/{project_id}/files/{file_id}"): Case("project"),
    # chat
    ("POST", "/api/v1/projects/{project_id}/chat"): Case("project", {"json": {"question": f"Show {CANARY}"}}),
    ("GET", "/api/v1/projects/{project_id}/chat"): Case("project"),
    ("GET", "/api/v1/projects/{project_id}/chat/export"): Case("project"),
    ("GET", "/api/v1/projects/{project_id}/chat/{message_id}/provenance"): Case("project"),
    ("DELETE", "/api/v1/projects/{project_id}/chat"): Case("project"),
    # carbon, cadastre
    ("GET", "/api/v1/projects/{project_id}/carbon"): Case("project"),
    ("POST", "/api/v1/projects/{project_id}/carbon/recalculate"): Case("project"),
    # emission-factor library (carbon module)
    ("GET", "/api/v1/emission-factors/datasets"): Case("tenant"),
    # Called once per identity of A: the second creation is a name conflict within A (409).
    ("POST", "/api/v1/emission-factors/datasets"): Case(
        "tenant",
        {"json": {"name": "A factors", "dataset_version": "1", "licence_name": "A", "commercial_use_allowed": True}},
        statuses=(201, 409),
    ),
    ("GET", "/api/v1/emission-factors/datasets/{dataset_id}"): Case("tenant_object"),
    ("PATCH", "/api/v1/emission-factors/datasets/{dataset_id}"): Case("tenant_object", {"json": {"notes": "pwned"}}),
    ("DELETE", "/api/v1/emission-factors/datasets/{dataset_id}"): Case("tenant_object"),
    ("POST", "/api/v1/emission-factors/datasets/{dataset_id}/import"): Case("tenant_object", _factor_csv()),
    ("GET", "/api/v1/emission-factors/datasets/{dataset_id}/factors"): Case("tenant_object"),
    ("POST", "/api/v1/emission-factors/recalculate"): Case("tenant"),
    ("GET", "/api/v1/projects/{project_id}/cadastre"): Case("project"),
    ("GET", "/api/v1/projects/{project_id}/cadastre/kml"): Case("project"),
    # licensed corpora (module enabled for both tenants by the fixture)
    ("GET", "/api/v1/corpora"): Case("tenant"),
    # Called once per identity of A: the second creation is a name conflict within A (409).
    ("POST", "/api/v1/corpora"): Case(
        "tenant", {"json": {"name": "A norms", "licence_name": "A licence"}}, statuses=(201, 409)
    ),
    ("GET", "/api/v1/corpora/{corpus_id}"): Case("tenant_object"),
    ("PATCH", "/api/v1/corpora/{corpus_id}"): Case("tenant_object", {"json": {"licence_notes": "pwned"}}),
    ("DELETE", "/api/v1/corpora/{corpus_id}"): Case("tenant_object"),
    ("POST", "/api/v1/corpora/{corpus_id}/files"): Case("tenant_object", _upload()),
    ("GET", "/api/v1/corpora/{corpus_id}/files"): Case("tenant_object"),
    ("DELETE", "/api/v1/corpora/{corpus_id}/files/{corpus_file_id}"): Case("tenant_object"),
    ("GET", "/api/v1/projects/{project_id}/corpora"): Case("project"),
    ("PUT", "/api/v1/projects/{project_id}/corpora/{corpus_id}"): Case("project"),
    ("DELETE", "/api/v1/projects/{project_id}/corpora/{corpus_id}"): Case("project"),
    # tenant administration
    ("GET", "/api/v1/modules"): Case("tenant"),
    ("PUT", "/api/v1/admin/modules/{module_key}"): Case("tenant", {"json": {"enabled": True}}),
    ("GET", "/api/v1/admin/tenant"): Case("tenant"),
    ("PATCH", "/api/v1/admin/tenant"): Case("tenant", {"json": {"name": "Tenant A renamed"}}),
    ("GET", "/api/v1/admin/users"): Case("tenant"),
    ("GET", "/api/v1/admin/users/{user_id}"): Case("tenant_object"),
    ("PATCH", "/api/v1/admin/users/{user_id}"): Case("tenant_object", {"json": {"tenant_role": "tenant_admin"}}),
    ("DELETE", "/api/v1/admin/users/{user_id}"): Case("tenant_object"),
    ("GET", "/api/v1/admin/users/{user_id}/sessions"): Case("tenant_object"),
    ("POST", "/api/v1/admin/users/{user_id}/sessions/revoke"): Case("tenant_object", {"json": {}}),
    ("DELETE", "/api/v1/admin/users/{user_id}/mfa"): Case("tenant_object"),
    ("GET", "/api/v1/admin/security-policy"): Case("tenant"),
    ("PUT", "/api/v1/admin/security-policy"): Case("tenant", {"json": {"mfa_required": False}}),
    ("GET", "/api/v1/admin/role-mappings"): Case("tenant"),
    ("POST", "/api/v1/admin/role-mappings"): Case(
        "tenant", {"json": {"idp_value": "a-only-group", "tenant_role": "member"}}
    ),
    ("DELETE", "/api/v1/admin/role-mappings"): Case("tenant_object", {"params": {"idp_value": f"group-{CANARY}"}}),
    ("GET", "/api/v1/admin/audit-events"): Case("tenant"),
    ("GET", "/api/v1/admin/audit-events/export"): Case("tenant", {"params": {"format": "jsonl"}}),
    ("GET", "/api/v1/admin/audit-retention"): Case("tenant"),
    ("PUT", "/api/v1/admin/audit-retention"): Case("tenant", {"json": {"retention_days": 90}}),
    ("GET", "/api/v1/admin/invitations"): Case("tenant"),
    ("POST", "/api/v1/admin/invitations"): Case(
        "tenant", {"json": {"email": "a-only@example.com", "tenant_role": "member"}}
    ),
    ("DELETE", "/api/v1/admin/invitations/{invitation_id}"): Case("tenant_object"),
    # local accounts, before a tenant is resolved
    # Own sessions belong to the user, not to a tenant (local identity only).
    ("GET", "/api/v1/auth/sessions"): Case(
        "pre_login", covered_by=(f"{SESSION_TESTS}::test_sessions_list_client_metadata_and_current_flag",)
    ),
    ("DELETE", "/api/v1/auth/sessions/{session_id}"): Case(
        "pre_login", covered_by=(f"{SESSION_TESTS}::test_users_cannot_revoke_someone_elses_session",)
    ),
    ("POST", "/api/v1/auth/sessions/revoke-others"): Case(
        "pre_login", covered_by=(f"{SESSION_TESTS}::test_revoke_others_keeps_the_current_session",)
    ),
    # MFA of the signed-in local account and the second login step (no tenant yet).
    ("POST", "/api/v1/auth/login/mfa"): Case(
        "pre_login", covered_by=(f"{MFA_TESTS}::test_login_is_two_step_and_codes_cannot_be_replayed",)
    ),
    ("GET", "/api/v1/auth/mfa"): Case("pre_login", covered_by=(f"{MFA_TESTS}::test_mfa_routes_need_a_local_session",)),
    ("POST", "/api/v1/auth/mfa/enroll"): Case(
        "pre_login", covered_by=(f"{MFA_TESTS}::test_enrolment_requires_password_and_a_valid_code",)
    ),
    ("POST", "/api/v1/auth/mfa/enroll/confirm"): Case(
        "pre_login", covered_by=(f"{MFA_TESTS}::test_enrolment_requires_password_and_a_valid_code",)
    ),
    ("POST", "/api/v1/auth/mfa/disable"): Case(
        "pre_login", covered_by=(f"{MFA_TESTS}::test_disable_requires_password_and_code",)
    ),
    ("POST", "/api/v1/auth/mfa/recovery-codes"): Case(
        "pre_login", covered_by=(f"{MFA_TESTS}::test_recovery_codes_can_be_regenerated_with_a_totp_code",)
    ),
    # Passkeys of the signed-in local account and the passkey login step (no tenant yet).
    ("POST", "/api/v1/auth/login/webauthn"): Case(
        "pre_login", covered_by=(f"{PASSKEY_TESTS}::test_register_list_and_sign_in_with_a_passkey",)
    ),
    ("GET", "/api/v1/auth/mfa/passkeys"): Case(
        "pre_login", covered_by=(f"{PASSKEY_TESTS}::test_register_list_and_sign_in_with_a_passkey",)
    ),
    ("POST", "/api/v1/auth/mfa/passkeys/register/options"): Case(
        "pre_login", covered_by=(f"{PASSKEY_TESTS}::test_registration_needs_totp_and_the_password",)
    ),
    ("POST", "/api/v1/auth/mfa/passkeys"): Case(
        "pre_login", covered_by=(f"{PASSKEY_TESTS}::test_expired_or_foreign_registration_token_is_refused",)
    ),
    ("DELETE", "/api/v1/auth/mfa/passkeys/{passkey_id}"): Case(
        "pre_login", covered_by=(f"{PASSKEY_TESTS}::test_remove_a_passkey_needs_the_password",)
    ),
    ("GET", "/api/v1/auth/config"): Case("pre_login", covered_by=(f"{LOCAL_AUTH_TESTS}::test_auth_config_and_disabled_local_auth",)),
    ("POST", "/api/v1/auth/login"): Case(
        "pre_login",
        {"json": {"email": f"{CANARY}@b.example", "password": PASSWORD}},
        (f"{LOCAL_AUTH_TESTS}::test_local_user_of_tenant_a_cannot_act_in_tenant_b",),
    ),
    ("POST", "/api/v1/auth/refresh"): Case("pre_login", covered_by=(f"{LOCAL_AUTH_TESTS}::test_refresh_rotates_and_detects_reuse",)),
    ("POST", "/api/v1/auth/logout"): Case("pre_login", covered_by=(f"{LOCAL_AUTH_TESTS}::test_logout_revokes_the_session",)),
    ("POST", "/api/v1/auth/password/change"): Case(
        "pre_login", covered_by=(f"{LOCAL_AUTH_TESTS}::test_password_change_ends_other_sessions",)
    ),
    ("POST", "/api/v1/auth/password/reset-request"): Case(
        "pre_login", {"json": {"email": f"{CANARY}@b.example"}}, (f"{LOCAL_AUTH_TESTS}::test_password_reset_flow",)
    ),
    ("POST", "/api/v1/auth/password/reset"): Case("pre_login", covered_by=(f"{LOCAL_AUTH_TESTS}::test_password_reset_flow",)),
    ("POST", "/api/v1/auth/invitations/accept"): Case(
        "pre_login", covered_by=(f"{LOCAL_AUTH_TESTS}::test_invitation_token_cannot_be_redirected_to_another_tenant",)
    ),
}


def _api_endpoints() -> list[tuple[str, str]]:
    return sorted(
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1")
        for method in route.methods
    )


def _order(endpoint: tuple[str, str]) -> tuple[int, str, str]:
    """Reads and creations first, deletions last (a deletion must not hide a later probe)."""
    method, path = endpoint
    return (1 if method == "DELETE" else 0, path, method)


# --------------------------------------------------------------------------- world


@dataclass
class World:
    client: TestClient
    db: ThrowAwayDatabase
    tenants: SeededTenants
    alice: dict[str, str]  # OIDC tenant admin of A
    ada: dict[str, str]  # local-account tenant admin of A
    bob: dict[str, str]  # OIDC tenant admin of B
    ids: dict[str, str]
    chat_tenants: list

    def fill(self, path: str, **overrides: str) -> str:
        values = {**self.ids, **overrides}
        return re.sub(r"\{(\w+)\}", lambda m: values[m.group(1)], path)

    def kwargs(self, case: Case) -> dict[str, Any]:
        def resolve(value: Any) -> Any:
            if isinstance(value, str):
                return self.fill(value) if re.fullmatch(r"\{\w+\}", value) else value
            if isinstance(value, dict):
                return {k: resolve(v) for k, v in value.items()}
            return value

        return {key: (value if key == "files" else resolve(value)) for key, value in case.body.items()}


def _token(provider: FakeOIDCProvider, sub: str, tid: str, roles: list[str], email: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {provider.token(sub=sub, tid=tid, roles=roles, email=email)}"}


def _ok(response) -> Any:  # noqa: ANN001
    assert response.status_code < 400, (response.request.method, str(response.request.url), response.text)
    return response.json() if response.content else None


@pytest.fixture()
def world(
    empty_database: ThrowAwayDatabase,
    database_url: str,
    two_tenants: SeededTenants,
    oidc_provider: FakeOIDCProvider,
    local_auth: LocalAuth,
    monkeypatch: pytest.MonkeyPatch,
):
    chat_tenants: list = []

    def _fake_chat(**kwargs: Any) -> dict[str, Any]:
        chat_tenants.append(kwargs["tenant"].slug)
        return {"route": "vector_search", "response": f"Answer about {CANARY}", "sources": []}

    async def _no_ingestion(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("backend.api.routes.chat.run_chat_graph", _fake_chat)
    monkeypatch.setattr("backend.api.routes.files._run_ingestion_task", _no_ingestion)
    monkeypatch.setattr("backend.api.routes.corpora._run_corpus_ingestion_task", _no_ingestion)
    monkeypatch.setattr("backend.modules.cadastre.hooks.ingest_project_address", lambda **_kw: {"status": "skipped"})
    with get_connection(empty_database.owner_url) as owner:
        set_tenant_name(owner, "tenant-b", f"Tenant B {CANARY}")

    alice = _token(oidc_provider, "alice", "org-a", [ADMIN_ROLE], "alice@a.example")
    bob = _token(oidc_provider, "bob", "org-b", [ADMIN_ROLE], f"bob-{CANARY}@b.example")
    b_member = _token(oidc_provider, "b-member", "org-b", [CREATOR_ROLE], f"{CANARY}@b.example")
    with TestClient(app) as client:
        ids: dict[str, str] = {}
        # Tenant A: a project with a file, a local-account admin (ada).
        ids["a_project"] = str(_ok(client.post("/api/v1/projects", json={"name": "A project"}, headers=alice))["id"])
        ids["a_file"] = str(_ok(client.post(f"/api/v1/projects/{ids['a_project']}/files", headers=alice, **_upload()))["id"])
        _ok(client.post("/api/v1/admin/invitations", json={"email": "ada@a.example", "tenant_role": "tenant_admin"}, headers=alice))
        token = local_auth.notifications[-1].link.split("#token=", 1)[1]
        accepted = _ok(client.post("/api/v1/auth/invitations/accept", json={"token": token, "password": PASSWORD}, headers=CSRF))
        ada = {"Authorization": f"Bearer {accepted['access_token']}"}

        # Tenant B: everything carries the canary.
        ids["b_member_id"] = _ok(client.get("/api/v1/me/access", headers=b_member))["user_id"]
        project_b = _ok(client.post("/api/v1/projects", json={"name": f"B {CANARY}", "description": CANARY}, headers=bob))
        ids["project_id"] = str(project_b["id"])
        upload = {"files": {"uploaded_file": (f"{CANARY}.pdf", PDF_BYTES, "application/pdf")}}
        ids["file_id"] = str(_ok(client.post(f"/api/v1/projects/{ids['project_id']}/files", headers=bob, **upload))["id"])
        _ok(client.post(f"/api/v1/projects/{ids['project_id']}/chat", json={"question": f"About {CANARY}?"}, headers=bob))
        history = _ok(client.get(f"/api/v1/projects/{ids['project_id']}/chat", headers=bob))
        ids["message_id"] = str(next(m["id"] for m in history if m["role"] == "assistant"))
        ids["module_key"] = "carbon"
        ids["session_id"] = "00000000-0000-0000-0000-000000000000"
        ids["passkey_id"] = "00000000-0000-0000-0000-000000000000"
        _ok(client.post(
            f"/api/v1/projects/{ids['project_id']}/members",
            json={"user_id": ids["b_member_id"], "project_role": "inspector"},
            headers=bob,
        ))
        ids["user_id"] = ids["b_member_id"]
        _ok(client.post(f"/api/v1/projects/{ids['project_id']}/chat", json={"question": f"Mine {CANARY}"}, headers=b_member))
        _ok(client.post("/api/v1/admin/role-mappings", json={"idp_value": f"group-{CANARY}", "tenant_role": "auditor"}, headers=bob))
        invitation = _ok(client.post("/api/v1/admin/invitations", json={"email": f"invitee-{CANARY}@b.example"}, headers=bob))
        ids["invitation_id"] = invitation["id"]
        # Licensed corpora: B's corpus (canary in name, licence and document) enabled on B's project.
        _ok(client.put("/api/v1/admin/modules/corpora", json={"enabled": True}, headers=alice))
        _ok(client.put("/api/v1/admin/modules/corpora", json={"enabled": True}, headers=bob))
        ids["a_corpus"] = str(_ok(client.post("/api/v1/corpora", json={"name": "A norms 0", "licence_name": "A"}, headers=alice))["id"])
        corpus_b = _ok(client.post(
            "/api/v1/corpora",
            json={"name": f"Norms {CANARY}", "licence_name": f"Licence {CANARY}", "licensor": CANARY, "licence_notes": CANARY},
            headers=bob,
        ))
        ids["corpus_id"] = str(corpus_b["id"])
        upload_b = {"files": {"uploaded_file": (f"norm-{CANARY}.pdf", PDF_BYTES, "application/pdf")}}
        ids["corpus_file_id"] = str(_ok(client.post(f"/api/v1/corpora/{ids['corpus_id']}/files", headers=bob, **upload_b))["id"])
        _ok(client.put(f"/api/v1/projects/{ids['project_id']}/corpora/{ids['corpus_id']}", headers=bob))
        # Emission factors: B's dataset and factor carry the canary; B's project has a computed row.
        dataset_b = _ok(client.post(
            "/api/v1/emission-factors/datasets",
            json={"name": f"Factors {CANARY}", "dataset_version": "1", "licence_name": f"Licence {CANARY}",
                  "commercial_use_allowed": True, "notes": CANARY},
            headers=bob,
        ))
        ids["dataset_id"] = str(dataset_b["id"])
        csv_b = f"material_key,declared_unit,kgco2e_per_unit,data_quality_tier\nalloy-{CANARY},m3,7,default\n".encode()
        _ok(client.post(
            f"/api/v1/emission-factors/datasets/{ids['dataset_id']}/import",
            files={"uploaded_file": ("b.csv", csv_b, "text/csv")},
            headers=bob,
        ))
        with get_connection(empty_database.owner_url) as owner, tenant_tx(owner, two_tenants.b.for_job("seed")):
            create_carbon_report(owner, int(ids["project_id"]), None, f"alloy-{CANARY}", 2.0)
        _ok(client.post(f"/api/v1/projects/{ids['project_id']}/carbon/recalculate", headers=bob))
        chat_tenants.clear()
        yield World(client, empty_database, two_tenants, alice, ada, bob, ids, chat_tenants)


# --------------------------------------------------------------------------- tenant B snapshot


# Shared registry tables that reference a tenant without being tenant-owned: read before the
# tenant is known (tenant resolution), read-only for the runtime role, no RLS by design
# (ADR 0001, migration core/0003). Any other table with a tenant_id column must have forced RLS.
SHARED_TABLES_WITH_TENANT_ID = {"tenant_identities"}


def _tenant_tables(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT c.relname FROM pg_class c
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
        ORDER BY c.relname
        """
    ).fetchall()
    return [row["relname"] for row in rows if row["relname"] not in SHARED_TABLES_WITH_TENANT_ID]


def _snapshot_b(world: World) -> dict[str, Any]:
    """Digest of every tenant-owned row of B, B's registry rows and B's stored files."""
    snapshot: dict[str, Any] = {}
    with get_connection(world.db.owner_url) as conn:
        tables = _tenant_tables(conn)
        with tenant_tx(conn, world.tenants.b):  # the owner is subject to RLS too
            for table in tables:
                row = conn.execute(
                    f"SELECT count(*) AS n, md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) AS digest "  # noqa: S608
                    f"FROM {table} t"
                ).fetchone()
                snapshot[table] = (row["n"], row["digest"])
        snapshot["tenants"] = conn.execute(
            "SELECT slug, name, status FROM tenants WHERE id = %s", (world.tenants.b.tenant_id,)
        ).fetchone()
        snapshot["tenant_identities"] = conn.execute(
            "SELECT issuer, external_id FROM tenant_identities WHERE tenant_id = %s ORDER BY 1, 2",
            (world.tenants.b.tenant_id,),
        ).fetchall()
    root = settings.STORAGE_ROOT / "tenants" / str(world.tenants.b.tenant_id)
    snapshot["files_on_disk"] = sorted(
        (str(p.relative_to(root)), hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.rglob("*") if p.is_file()
    )
    assert snapshot["projects"][0] == 1 and snapshot["files_on_disk"], "tenant B was not seeded"
    return snapshot


# --------------------------------------------------------------------------- tests


def test_every_route_declares_an_isolation_case() -> None:
    """A new /api/v1 route fails here until it gets an entry in ISOLATION_CASES."""
    endpoints = set(_api_endpoints())
    missing = sorted(endpoints - set(ISOLATION_CASES))
    stale = sorted(set(ISOLATION_CASES) - endpoints)
    assert missing == [], f"Routes without a cross-tenant isolation case: {missing}"
    assert stale == [], f"Isolation cases for routes that no longer exist: {stale}"
    for (method, path), case in ISOLATION_CASES.items():
        assert case.kind in {"project", "tenant_object", "tenant", "identity", "pre_login"}, (method, path)
        assert (case.kind == "project") == ("{project_id}" in path), (method, path)
        assert (case.kind == "pre_login") == path.startswith("/api/v1/auth/"), (method, path)
        if case.kind == "pre_login":
            assert case.covered_by, (method, path)


def test_pre_login_references_point_at_existing_tests() -> None:
    for case in ISOLATION_CASES.values():
        for reference in case.covered_by:
            module, name = reference.split("::")
            assert callable(getattr(importlib.import_module(module), name, None)), reference


def test_tenant_a_cannot_reach_tenant_b_through_any_route(world: World) -> None:
    before = _snapshot_b(world)
    problems: list[tuple] = []

    def check(method: str, path: str, case: Case, expected: set[int] | None, headers: dict[str, str], **fill: str) -> None:
        url = world.fill(path, **fill)
        response = world.client.request(method, url, headers=headers, **world.kwargs(case))
        status_ok = response.status_code < 400 if expected is None else response.status_code in expected
        if not status_ok or response.status_code >= 500 or CANARY in response.text:
            problems.append((method, url, expected or "2xx", response.status_code, response.text[:200]))

    for method, path in sorted(ISOLATION_CASES, key=_order):
        case = ISOLATION_CASES[(method, path)]
        for headers in (world.alice, world.ada):
            if case.kind == "project":
                # B's project (and B's file, member).
                check(method, path, case, {404}, headers)
                # A's own project addressing B's file or member.
                if any(f"{{{key}}}" in path for key in ("file_id", "user_id", "message_id", "corpus_id")):
                    check(method, path, case, {404}, headers, project_id=world.ids["a_project"])
            elif case.kind == "tenant_object":
                check(method, path, case, {404}, headers)
                # A's own corpus addressing B's corpus document.
                if "{corpus_file_id}" in path:
                    check(method, path, case, {404}, headers, corpus_id=world.ids["a_corpus"])
            elif case.kind in {"tenant", "identity"}:
                check(method, path, case, set(case.statuses) or None, headers)
            else:  # pre_login: whatever the outcome, nothing of B
                check(method, path, case, set(range(200, 500)), headers)

    # Adding B's member (by id or by email) to A's own project is refused.
    a_members = f"/api/v1/projects/{world.ids['a_project']}/members"
    for body in ({"user_id": world.ids["b_member_id"]}, {"email": f"{CANARY}@b.example"}):
        response = world.client.post(a_members, json={**body, "project_role": "viewer"}, headers=world.alice)
        if response.status_code != 404 or CANARY in response.text:
            problems.append(("POST", a_members, body, response.status_code, response.text[:200]))

    assert problems == []
    assert world.chat_tenants.count("tenant-b") == 0  # the assistant never ran in B for A
    assert _snapshot_b(world) == before


@pytest.mark.parametrize("identity", ["oidc", "local"])
def test_x_tenant_header_cannot_select_a_tenant_the_user_is_not_a_member_of(world: World, identity: str) -> None:
    before = _snapshot_b(world)
    headers = {**(world.alice if identity == "oidc" else world.ada), "X-Tenant": "tenant-b"}
    problems: list[tuple] = []
    for method, path in sorted(ISOLATION_CASES, key=_order):
        case = ISOLATION_CASES[(method, path)]
        url = world.fill(path)  # B's own ids: the header must not unlock them
        response = world.client.request(method, url, headers=headers, **world.kwargs(case))
        if case.kind in {"identity", "pre_login"}:
            ok = response.status_code < 500  # no tenant resolution on these routes
        else:
            ok = response.status_code == 403
        if not ok or CANARY in response.text:
            problems.append((method, url, response.status_code, response.text[:200]))
    assert problems == []
    assert world.chat_tenants == []
    assert _snapshot_b(world) == before


def test_tenant_lists_show_only_the_callers_tenant(world: World) -> None:
    client, alice = world.client, world.alice
    me = _ok(client.get("/api/v1/me", headers=alice))
    assert me["available_tenants"] == [{"slug": "tenant-a", "name": "Tenant A"}]
    access = _ok(client.get("/api/v1/me/access", headers=alice))
    assert [p["project_id"] for p in access["projects"]] == [int(world.ids["a_project"])]
    assert [p["id"] for p in _ok(client.get("/api/v1/projects", headers=alice))] == [int(world.ids["a_project"])]
    users = _ok(client.get("/api/v1/admin/users", headers=alice))
    assert world.ids["b_member_id"] not in {u["user_id"] for u in users}
    for path in (
        "/api/v1/admin/role-mappings",
        "/api/v1/admin/invitations",
        "/api/v1/admin/audit-events",
        "/api/v1/admin/audit-events/export",
        "/api/v1/corpora",
        f"/api/v1/projects/{world.ids['a_project']}/corpora",
        "/api/v1/emission-factors/datasets",
        f"/api/v1/projects/{world.ids['a_project']}/carbon",
    ):
        assert CANARY not in client.get(path, headers=alice).text, path
    assert CANARY in client.get("/api/v1/corpora", headers=world.bob).text
    assert CANARY in client.get("/api/v1/emission-factors/datasets", headers=world.bob).text
    b_carbon = _ok(client.get(f"/api/v1/projects/{world.ids['project_id']}/carbon", headers=world.bob))
    assert b_carbon["matched_count"] == 1 and CANARY in b_carbon["disclaimer"]
    # Bob does see his own data: the checks above are not vacuous.
    assert CANARY in client.get("/api/v1/admin/audit-events", headers=world.bob).text
    assert CANARY in client.get("/api/v1/admin/audit-events/export", headers=world.bob).text
    assert CANARY in client.get("/api/v1/admin/role-mappings", headers=world.bob).text


def test_every_tenant_id_table_has_forced_rls(world: World) -> None:
    """Catalog check: no table with a tenant_id column may exist without forced RLS and a policy."""
    with get_connection(world.db.admin_url) as conn:
        rows = conn.execute(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                   (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) AS policies
            FROM pg_class c
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
            ORDER BY c.relname
            """
        ).fetchall()
    names = {row["relname"] for row in rows}
    assert {"projects", "files", "chunks", "chunk_embeddings", "chat_messages", "audit_events"} <= names
    assert SHARED_TABLES_WITH_TENANT_ID <= names  # stale allow-list entries fail here
    unprotected = [
        row["relname"]
        for row in rows
        if row["relname"] not in SHARED_TABLES_WITH_TENANT_ID
        and not (row["relrowsecurity"] and row["relforcerowsecurity"] and row["policies"] > 0)
    ]
    assert unprotected == []
    # The shared registry stays read-only for the runtime role (its writes would cross tenants).
    with get_connection(world.db.app_url) as conn:
        writable = conn.execute(
            "SELECT has_table_privilege(current_user, 'tenant_identities', 'INSERT, UPDATE, DELETE') AS w"
        ).fetchone()["w"]
    assert writable is False
