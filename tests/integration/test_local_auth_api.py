"""Local accounts end to end (ticket #206): invitations, login, refresh rotation, logout,
password change and reset, CSRF, rate limits, tenant isolation, audit hygiene, CLI bootstrap.

Runs with both issuers on: tenant admins sign in through the fake OIDC provider, invitees get
local accounts, as in a mixed deployment.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from http.cookies import SimpleCookie
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend import tenants as tenants_cli
from backend.core import local_auth, passwords
from backend.core.config import settings
from backend.core.rate_limit import reset_limiters
from backend.db.database import get_connection
from backend.db.tenancy import TenantContext, tenant_tx
from backend.main import app
from tests.conftest import ADMIN_ROLE, FakeOIDCProvider, LocalAuth, SeededTenants, ThrowAwayDatabase

PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "another long passphrase"
CSRF = {"X-Requested-With": "XMLHttpRequest"}


class Env:
    def __init__(self, client: TestClient, provider: FakeOIDCProvider, local: LocalAuth, tenants: SeededTenants, db: ThrowAwayDatabase):
        self.client, self.provider, self.local, self.tenants, self.db = client, provider, local, tenants, db
        self.admin_a = self.oidc("admin-a", "org-a", [ADMIN_ROLE])
        self.admin_b = self.oidc("admin-b", "org-b", [ADMIN_ROLE])

    def oidc(self, sub: str, tid: str, roles: list[str] | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.provider.token(sub=sub, tid=tid, roles=roles or [])}"}

    def invite(self, email: str, *, admin: dict[str, str] | None = None, role: str = "member") -> str:
        """Invite through the admin API; returns the one-time token sent by the notifier."""
        before = len(self.local.notifications)
        response = self.client.post(
            "/api/v1/admin/invitations", json={"email": email, "tenant_role": role}, headers=admin or self.admin_a
        )
        assert response.status_code == 201, response.text
        (notification,) = self.local.notifications[before:]
        assert notification.kind == "invitation" and notification.email == email.lower()
        return notification.link.split("#token=", 1)[1]

    def accept(self, token: str, password: str = PASSWORD, **extra: Any):  # noqa: ANN201
        return self.client.post(
            "/api/v1/auth/invitations/accept", json={"token": token, "password": password, **extra}, headers=CSRF
        )

    def member(self, email: str, *, role: str = "member", admin: dict[str, str] | None = None) -> dict[str, Any]:
        """A local account that accepted an invitation; returns the token response."""
        response = self.accept(self.invite(email, admin=admin, role=role))
        assert response.status_code == 200, response.text
        return response.json()

    def login(self, email: str, password: str = PASSWORD, **kwargs: Any):  # noqa: ANN201
        return self.client.post("/api/v1/auth/login", json={"email": email, "password": password}, headers=CSRF, **kwargs)

    def owner(self) -> psycopg.Connection:
        return get_connection(self.db.owner_url)

    def audit_rows(self, tenant: TenantContext) -> list[dict[str, Any]]:
        with self.owner() as conn, tenant_tx(conn, tenant):
            return conn.execute("SELECT action, resource, outcome, user_id, details FROM audit_events ORDER BY id").fetchall()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def env(
    empty_database: ThrowAwayDatabase,
    database_url: str,
    two_tenants: SeededTenants,
    oidc_provider: FakeOIDCProvider,
    local_auth: LocalAuth,
) -> Env:
    # https base URL: the refresh cookie is Secure, httpx only sends it over https.
    with TestClient(app, base_url="https://testserver") as client:
        yield Env(client, oidc_provider, local_auth, two_tenants, empty_database)


def refresh_cookie(response) -> SimpleCookie:  # noqa: ANN001
    cookie = SimpleCookie()
    cookie.load(response.headers["set-cookie"])
    return cookie


# --------------------------------------------------------------------------- invitations


def test_invitation_flow_creates_account_and_membership(env: Env) -> None:
    token = env.invite("New.User@Example.com", role="auditor")
    listed = env.client.get("/api/v1/admin/invitations", headers=env.admin_a).json()
    assert [(i["email"], i["tenant_role"], i["status"]) for i in listed] == [("new.user@example.com", "auditor", "pending")]
    assert token not in json.dumps(listed)

    weak = env.accept(token, password="short")
    assert weak.status_code == 422 and "at least 12" in weak.json()["detail"]
    accepted = env.accept(token, display_name="New User")
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["user"]["email"] == "new.user@example.com" and body["user"]["display_name"] == "New User"
    assert [t["slug"] for t in body["tenants"]] == ["tenant-a"]
    assert body["refresh_token"] is None  # cookie delivery

    access = env.client.get("/api/v1/me/access", headers=bearer(body["access_token"])).json()
    assert access["tenant"]["slug"] == "tenant-a" and access["tenant_role"] == "auditor"
    me = env.client.get("/api/v1/me", headers=bearer(body["access_token"])).json()
    assert me["auth_method"] == "local" and me["issuer"] == settings.LOCAL_AUTH_ISSUER

    assert env.accept(token).status_code == 400  # single use
    statuses = {i["status"] for i in env.client.get("/api/v1/admin/invitations", headers=env.admin_a).json()}
    assert statuses == {"accepted"}
    with env.owner() as conn:
        identity = conn.execute(
            "SELECT issuer, subject FROM user_identities WHERE user_id = %s", (uuid.UUID(body["user"]["id"]),)
        ).fetchone()
    assert identity == {"issuer": settings.LOCAL_AUTH_ISSUER, "subject": body["user"]["id"]}


def test_existing_account_joins_another_tenant_with_its_password(env: Env) -> None:
    env.member("ada@example.com")
    token = env.invite("ada@example.com", admin=env.admin_b)
    assert env.accept(token, password="wrong password here").status_code == 400
    joined = env.accept(token)
    assert joined.status_code == 200, joined.text
    assert sorted(t["slug"] for t in joined.json()["tenants"]) == ["tenant-a", "tenant-b"]
    access = bearer(joined.json()["access_token"])
    selection = env.client.get("/api/v1/projects", headers=access)
    assert selection.status_code == 400 and selection.json()["detail"]["tenants"] == ["tenant-a", "tenant-b"]
    assert env.client.get("/api/v1/projects", headers={**access, "X-Tenant": "tenant-b"}).status_code == 200


def test_invitations_can_be_revoked_and_replaced(env: Env) -> None:
    first = env.invite("bob@example.com")
    second = env.invite("bob@example.com")  # replaces the first
    invitations = env.client.get("/api/v1/admin/invitations", headers=env.admin_a).json()
    assert sorted(i["status"] for i in invitations) == ["pending", "revoked"]
    assert env.accept(first).status_code == 400
    pending = next(i for i in invitations if i["status"] == "pending")
    assert env.client.delete(f"/api/v1/admin/invitations/{pending['id']}", headers=env.admin_a).status_code == 204
    assert env.client.delete(f"/api/v1/admin/invitations/{pending['id']}", headers=env.admin_a).status_code == 404
    assert env.accept(second).status_code == 400
    # Another tenant's admin cannot see or revoke it (RLS).
    assert env.client.get("/api/v1/admin/invitations", headers=env.admin_b).json() == []
    assert env.client.delete(f"/api/v1/admin/invitations/{pending['id']}", headers=env.admin_b).status_code == 404


def test_invitation_token_cannot_be_redirected_to_another_tenant(env: Env) -> None:
    token = env.invite("eve@example.com")
    _tenant, secret = token.split(".", 1)
    forged = f"{env.tenants.b.tenant_id}.{secret}"
    assert env.accept(forged).status_code == 400
    assert env.accept("garbage").status_code == 400


def test_expired_invitation_is_refused(env: Env) -> None:
    token = env.invite("late@example.com")
    with env.owner() as conn, tenant_tx(conn, env.tenants.a):
        conn.execute("UPDATE tenant_invitations SET expires_at = now() - interval '1 second'")
    assert env.accept(token).status_code == 400
    assert env.client.get("/api/v1/admin/invitations", headers=env.admin_a).json()[0]["status"] == "expired"


def test_only_tenant_admins_manage_invitations(env: Env) -> None:
    member = env.oidc("plain", "org-a")
    assert env.client.post("/api/v1/admin/invitations", json={"email": "x@example.com"}, headers=member).status_code == 403
    assert env.client.get("/api/v1/admin/invitations", headers=member).status_code == 403
    bad = env.client.post("/api/v1/admin/invitations", json={"email": "not-an-email"}, headers=env.admin_a)
    assert bad.status_code == 422


# --------------------------------------------------------------------------- login


def test_login_sets_a_strict_refresh_cookie(env: Env) -> None:
    env.member("ada@example.com")
    response = env.login("  ADA@example.com ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] == settings.LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS
    cookie = refresh_cookie(response)["bi_refresh"]
    assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "strict"
    assert cookie["path"] == "/api/v1/auth" and int(cookie["max-age"]) == settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS
    assert env.client.get("/api/v1/projects", headers=bearer(body["access_token"])).status_code == 200


def test_login_errors_are_generic_and_constant_work(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.member("ada@example.com")
    verifications: list[str] = []
    real = passwords.verify_password
    monkeypatch.setattr(passwords, "verify_password", lambda h, p: verifications.append(h) or real(h, p))
    monkeypatch.setattr(local_auth, "verify_password", passwords.verify_password)

    unknown = env.login("nobody@example.com")
    wrong = env.login("ada@example.com", "wrong password here")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json() == {"detail": "Invalid email or password."}
    assert len(verifications) == 2  # the unknown email still ran one (dummy) verification


def test_lockout_after_repeated_failures(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_LOCKOUT_THRESHOLD", 3)
    env.member("ada@example.com")
    for _ in range(3):
        assert env.login("ada@example.com", "wrong password here").status_code == 401
    locked = env.login("ada@example.com")  # right password, but locked: same generic answer
    assert locked.status_code == 401 and locked.json() == {"detail": "Invalid email or password."}
    with env.owner() as conn:
        conn.execute("UPDATE local_credentials SET locked_until = now() - interval '1 second'")
    assert env.login("ada@example.com").status_code == 200
    reasons = [r["details"].get("reason") for r in env.audit_rows(env.tenants.a) if r["action"] == "auth.login" and r["outcome"] == "denied"]
    assert reasons == ["password", "password", "locked_now", "locked"]


def test_body_delivery_is_opt_in(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.member("ada@example.com")
    payload = {"email": "ada@example.com", "password": PASSWORD, "token_delivery": "body"}
    assert env.client.post("/api/v1/auth/login", json=payload, headers=CSRF).status_code == 400
    monkeypatch.setattr(settings, "LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN", True)
    native = TestClient(app, base_url="https://testserver")  # fresh cookie jar
    response = native.post("/api/v1/auth/login", json=payload, headers=CSRF)
    assert response.status_code == 200 and "set-cookie" not in response.headers
    refresh_token = response.json()["refresh_token"]
    rotated = native.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token}, headers=CSRF)
    assert rotated.status_code == 200 and rotated.json()["refresh_token"] not in {None, refresh_token}
    assert native.post("/api/v1/auth/logout", json={"refresh_token": rotated.json()["refresh_token"]}, headers=CSRF).status_code == 204


# --------------------------------------------------------------------------- refresh and logout


def test_refresh_rotates_and_detects_reuse(env: Env) -> None:
    env.member("ada@example.com")
    login = env.login("ada@example.com")
    first = refresh_cookie(login)["bi_refresh"].value

    rotated = env.client.post("/api/v1/auth/refresh", headers=CSRF)
    assert rotated.status_code == 200, rotated.text
    second = refresh_cookie(rotated)["bi_refresh"].value
    assert second != first
    new_access = bearer(rotated.json()["access_token"])
    assert env.client.get("/api/v1/projects", headers=new_access).status_code == 200

    # An attacker replays the first (already rotated) token: the whole session is revoked.
    attacker = TestClient(app, base_url="https://testserver", cookies={"bi_refresh": first})
    replay = attacker.post("/api/v1/auth/refresh", headers=CSRF)
    assert replay.status_code == 401
    assert env.client.post("/api/v1/auth/refresh", headers=CSRF).status_code == 401  # legitimate one too
    assert env.client.get("/api/v1/projects", headers=new_access).status_code == 401  # access token of the session
    events = [r for r in env.audit_rows(env.tenants.a) if r["action"] == "auth.refresh_reuse"]
    assert len(events) == 1 and events[0]["outcome"] == "denied"


def test_refresh_requires_a_token_and_expires(env: Env) -> None:
    assert env.client.post("/api/v1/auth/refresh", headers=CSRF).status_code == 401
    env.member("ada@example.com")
    env.login("ada@example.com")
    with env.owner() as conn:
        conn.execute("UPDATE refresh_token_families SET expires_at = now() - interval '1 second'")
    response = env.client.post("/api/v1/auth/refresh", headers=CSRF)
    assert response.status_code == 401
    assert 'bi_refresh=""' in response.headers["set-cookie"]  # cleared


def test_logout_revokes_the_session(env: Env) -> None:
    env.member("ada@example.com")
    login = env.login("ada@example.com")
    access = bearer(login.json()["access_token"])
    other_device = TestClient(app, base_url="https://testserver").post(  # a second session stays open
        "/api/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD}, headers=CSRF
    )
    logout = env.client.post("/api/v1/auth/logout", headers=CSRF)
    assert logout.status_code == 204 and 'bi_refresh=""' in logout.headers["set-cookie"]
    assert env.client.get("/api/v1/projects", headers=access).status_code == 401
    assert env.client.get("/api/v1/me", headers=access).status_code == 200  # identity only, no data
    assert env.client.post("/api/v1/auth/refresh", headers=CSRF).status_code == 401
    assert env.client.get("/api/v1/projects", headers=bearer(other_device.json()["access_token"])).status_code == 200
    assert env.client.post("/api/v1/auth/logout", headers=CSRF).status_code == 204  # idempotent


# --------------------------------------------------------------------------- CSRF and CORS


@pytest.mark.parametrize("path", ["/api/v1/auth/refresh", "/api/v1/auth/logout", "/api/v1/auth/login"])
def test_cookie_endpoints_require_csrf_header_and_allowed_origin(env: Env, path: str) -> None:
    body = {"email": "a@example.com", "password": "x"} if path.endswith("login") else None
    assert env.client.post(path, json=body).status_code == 403
    evil = {**CSRF, "Origin": "https://evil.example"}
    assert env.client.post(path, json=body, headers=evil).status_code == 403
    assert env.client.post(path, json=body, headers={**CSRF, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    allowed = env.client.post(path, json=body, headers={**CSRF, "Origin": settings.CORS_ORIGINS[0]})
    assert allowed.status_code != 403


def test_cors_credentials_only_on_auth_paths(env: Env) -> None:
    origin = settings.CORS_ORIGINS[0]
    preflight = {"Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-requested-with"}
    auth = env.client.options("/api/v1/auth/refresh", headers=preflight)
    other = env.client.options("/api/v1/projects", headers={**preflight, "Access-Control-Request-Headers": "authorization"})
    assert auth.headers.get("access-control-allow-credentials") == "true"
    assert "access-control-allow-credentials" not in other.headers
    assert auth.headers["access-control-allow-origin"] == origin


# --------------------------------------------------------------------------- passwords


def test_password_change_ends_other_sessions(env: Env) -> None:
    env.member("ada@example.com")
    old = env.login("ada@example.com").json()
    old_access = bearer(old["access_token"])
    path = "/api/v1/auth/password/change"
    wrong = env.client.post(path, json={"current_password": "nope nope nope", "new_password": NEW_PASSWORD}, headers={**old_access, **CSRF})
    assert wrong.status_code == 400
    weak = env.client.post(path, json={"current_password": PASSWORD, "new_password": "tiny"}, headers={**old_access, **CSRF})
    assert weak.status_code == 422
    changed = env.client.post(path, json={"current_password": PASSWORD, "new_password": NEW_PASSWORD}, headers={**old_access, **CSRF})
    assert changed.status_code == 200, changed.text
    assert env.client.get("/api/v1/projects", headers=old_access).status_code == 401
    assert env.client.get("/api/v1/projects", headers=bearer(changed.json()["access_token"])).status_code == 200
    assert env.login("ada@example.com").status_code == 401
    assert env.login("ada@example.com", NEW_PASSWORD).status_code == 200
    # OIDC users have no local password.
    assert env.client.post(path, json={"current_password": "a", "new_password": NEW_PASSWORD}, headers={**env.admin_a, **CSRF}).status_code == 403


def test_password_reset_flow(env: Env) -> None:
    env.member("ada@example.com")
    session = env.login("ada@example.com").json()
    sent_before = len(env.local.notifications)
    unknown = env.client.post("/api/v1/auth/password/reset-request", json={"email": "nobody@example.com"}, headers=CSRF)
    known = env.client.post("/api/v1/auth/password/reset-request", json={"email": "ADA@example.com"}, headers=CSRF)
    assert unknown.status_code == known.status_code == 202 and unknown.json() == known.json()
    (notification,) = env.local.notifications[sent_before:]
    assert notification.kind == "password_reset" and "/auth/reset-password#token=" in notification.link
    token = notification.link.split("#token=", 1)[1]

    path = "/api/v1/auth/password/reset"
    assert env.client.post(path, json={"token": token, "new_password": "tiny"}, headers=CSRF).status_code == 422
    assert env.client.post(path, json={"token": token, "new_password": NEW_PASSWORD}, headers=CSRF).status_code == 204
    assert env.client.post(path, json={"token": token, "new_password": NEW_PASSWORD}, headers=CSRF).status_code == 400
    assert env.client.get("/api/v1/projects", headers=bearer(session["access_token"])).status_code == 401
    assert env.login("ada@example.com", NEW_PASSWORD).status_code == 200


def test_reset_token_expires_and_a_new_request_replaces_it(env: Env) -> None:
    env.member("ada@example.com")
    for _ in range(2):
        env.client.post("/api/v1/auth/password/reset-request", json={"email": "ada@example.com"}, headers=CSRF)
    first, second = (n.link.split("#token=", 1)[1] for n in env.local.notifications[-2:])
    path = "/api/v1/auth/password/reset"
    assert env.client.post(path, json={"token": first, "new_password": NEW_PASSWORD}, headers=CSRF).status_code == 400
    with env.owner() as conn:
        conn.execute("UPDATE password_reset_tokens SET expires_at = now() - interval '1 second'")
    assert env.client.post(path, json={"token": second, "new_password": NEW_PASSWORD}, headers=CSRF).status_code == 400


# --------------------------------------------------------------------------- rate limits


def test_login_is_rate_limited_per_ip_and_email(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.member("ada@example.com")
    reset_limiters()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTH_PER_IP_PER_MINUTE", 5)
    try:
        assert [env.login("ada@example.com", "wrong password here").status_code for _ in range(2)] == [401, 401]
        limited = env.login("ada@example.com")
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
        assert env.login("other@example.com").status_code == 401  # another email: own bucket
        # The per-IP budget covers every auth endpoint.
        statuses = [
            env.client.post("/api/v1/auth/password/reset-request", json={"email": f"u{i}@example.com"}, headers=CSRF).status_code
            for i in range(3)
        ]
        assert statuses[-1] == 429
    finally:
        reset_limiters()


# --------------------------------------------------------------------------- tenant isolation


def test_local_user_of_tenant_a_cannot_act_in_tenant_b(env: Env) -> None:
    project_b = env.client.post("/api/v1/projects", json={"name": "B secret"}, headers=env.admin_b).json()["id"]
    body = env.member("ada@example.com", role="tenant_admin")
    access = bearer(body["access_token"])
    assert env.client.get("/api/v1/projects", headers={**access, "X-Tenant": "tenant-b"}).status_code == 403
    assert env.client.get(f"/api/v1/projects/{project_b}", headers=access).status_code == 404
    assert env.client.get("/api/v1/admin/users", headers={**access, "X-Tenant": "tenant-b"}).status_code == 403
    # Even a validly signed token naming tenant B is refused: membership is checked per request.
    from backend.core.local_tokens import issue_access_token

    forged = issue_access_token(
        user_id=body["user"]["id"],
        session_id=json.loads(_payload(body["access_token"]))["sid"],
        tenant_ids=[str(env.tenants.b.tenant_id)],
    ).token
    assert env.client.get("/api/v1/projects", headers=bearer(forged)).status_code == 403


def _payload(token: str) -> str:
    import base64

    segment = token.split(".")[1]
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)).decode()


def test_membership_changes_apply_immediately(env: Env) -> None:
    body = env.member("ada@example.com")
    access = bearer(body["access_token"])
    user_id = body["user"]["id"]
    assert env.client.patch(f"/api/v1/admin/users/{user_id}", json={"status": "disabled"}, headers=env.admin_a).status_code == 200
    assert env.client.get("/api/v1/projects", headers=access).status_code == 403
    assert env.client.delete(f"/api/v1/admin/users/{user_id}", headers=env.admin_a).status_code == 204
    # Removed local users are not re-provisioned (no JIT membership for local accounts).
    assert env.client.get("/api/v1/projects", headers=access).status_code == 403
    assert env.login("ada@example.com").json()["tenants"] == []


def test_member_tenants_function_restores_the_tenant_setting(env: Env) -> None:
    body = env.member("ada@example.com")
    with get_connection(settings.DATABASE_URL) as conn, tenant_tx(conn, env.tenants.b):
        rows = conn.execute("SELECT * FROM local_auth_member_tenants(%s)", (uuid.UUID(body["user"]["id"]),)).fetchall()
        assert [r["slug"] for r in rows] == ["tenant-a"]
        assert conn.execute("SELECT app_current_tenant() AS t").fetchone()["t"] == env.tenants.b.tenant_id


# --------------------------------------------------------------------------- audit, config, CLI


def test_audit_events_contain_no_secrets(env: Env) -> None:
    token = env.invite("ada@example.com")
    body = env.accept(token).json()
    env.login("ada@example.com", "wrong password here")
    login = env.login("ada@example.com")
    env.client.post("/api/v1/auth/refresh", headers=CSRF)
    env.client.post("/api/v1/auth/password/change", json={"current_password": PASSWORD, "new_password": NEW_PASSWORD}, headers={**bearer(login.json()["access_token"]), **CSRF})
    env.client.post("/api/v1/auth/password/reset-request", json={"email": "ada@example.com"}, headers=CSRF)
    env.client.post("/api/v1/auth/logout", headers=CSRF)
    rows = env.audit_rows(env.tenants.a)
    actions = {r["action"] for r in rows}
    assert {"tenant.manage_users", "tenant.invitation_accept", "auth.login", "auth.password_change",
            "auth.password_reset_request", "auth.logout"} <= actions
    dump = json.dumps([r["details"] for r in rows] + [r["resource"] for r in rows], default=str)
    secrets = [PASSWORD, NEW_PASSWORD, "wrong password here", token, token.split(".", 1)[1], body["access_token"],
               refresh_cookie(login)["bi_refresh"].value, "$argon2id$"]
    secrets += [n.link.split("#token=", 1)[1] for n in env.local.notifications]
    assert not [s for s in secrets if s in dump]


def test_auth_config_and_disabled_local_auth(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    config = env.client.get("/api/v1/auth/config").json()
    assert config == {"auth_enabled": True, "oidc_enabled": True, "local_auth_enabled": True, "refresh_token_delivery": ["cookie"],
                      "mfa_methods": ["totp", "recovery_code", "webauthn"]}
    jwks = env.client.get("/.well-known/jwks.json").json()
    assert [k["kid"] for k in jwks["keys"]] == [_kid()]
    monkeypatch.setattr(settings, "LOCAL_AUTH_ENABLED", False)
    assert env.client.post("/api/v1/auth/login", json={"email": "a@b.c", "password": "x"}, headers=CSRF).status_code == 404
    assert env.client.get("/.well-known/jwks.json").status_code == 404
    assert env.client.get("/api/v1/admin/invitations", headers=env.admin_a).status_code == 404
    assert env.client.get("/api/v1/auth/config").json()["local_auth_enabled"] is False


def _kid() -> str:
    from backend.core.local_tokens import get_keyring

    return get_keyring().signing.kid


def test_cli_add_local_user_bootstraps_an_admin(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert tenants_cli.main(["add-local-user", "tenant-a", "--email", "Root@Example.com", "--role", "tenant_admin"]) == 0
    out = capsys.readouterr().out
    assert "root@example.com" in out and "/auth/accept-invitation#token=" in out
    token = out.split("Token (for POST /api/v1/auth/invitations/accept): ", 1)[1].strip()
    body = env.accept(token).json()
    access = env.client.get("/api/v1/me/access", headers=bearer(body["access_token"])).json()
    assert access["tenant_role"] == "tenant_admin" and "tenant.manage_users" in access["permissions"]
    assert tenants_cli.main(["add-local-user", "missing", "--email", "x@example.com", "--role", "member"]) == 1


def test_disabled_user_cannot_log_in_or_refresh(env: Env) -> None:
    body = env.member("ada@example.com")
    env.login("ada@example.com")
    with env.owner() as conn:
        conn.execute("UPDATE users SET status = 'disabled' WHERE id = %s", (uuid.UUID(body["user"]["id"]),))
    assert env.login("ada@example.com").status_code == 401
    assert env.client.post("/api/v1/auth/refresh", headers=CSRF).status_code == 401
    assert env.client.get("/api/v1/projects", headers=bearer(body["access_token"])).status_code == 401


def test_session_lifetime_is_absolute(env: Env) -> None:
    env.member("ada@example.com")
    env.login("ada@example.com")
    with env.owner() as conn:
        family = conn.execute("SELECT expires_at - created_at AS lifetime FROM refresh_token_families ORDER BY created_at DESC LIMIT 1").fetchone()
        token = conn.execute("SELECT expires_at - issued_at AS lifetime FROM refresh_tokens ORDER BY issued_at DESC LIMIT 1").fetchone()
    assert family["lifetime"] == timedelta(seconds=settings.LOCAL_AUTH_SESSION_MAX_SECONDS)
    assert token["lifetime"] == timedelta(seconds=settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS)
