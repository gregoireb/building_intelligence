"""Local-account sessions and housekeeping (ticket #211): list/revoke own sessions, tenant
admins revoking a member's sessions, client metadata, purge (CLI and advisory lock)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import auth_maintenance
from backend.core import auth_housekeeping
from backend.db.database import get_connection
from backend.db.tenancy import tenant_tx
from backend.main import app
from tests.integration import test_local_auth_api
from tests.integration.test_local_auth_api import CSRF, PASSWORD, Env, bearer

env = test_local_auth_api.env  # the local-accounts environment fixture

UA = "Mozilla/5.0 (X11; Linux x86_64) Firefox/133.0"


def device(ip: str = "203.0.113.7", user_agent: str = UA) -> TestClient:
    """Another browser: its own cookie jar, client address and User-Agent."""
    return TestClient(
        app,
        base_url="https://testserver",
        client=(ip, 50000),
        headers={"User-Agent": user_agent},
    )


def sign_in(client: TestClient, email: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/auth/login", json={"email": email, "password": PASSWORD}, headers=CSRF
    )
    assert response.status_code == 200, response.text
    return response.json()


def sessions(env: Env, access: str) -> list[dict[str, Any]]:
    response = env.client.get("/api/v1/auth/sessions", headers=bearer(access))
    assert response.status_code == 200, response.text
    return response.json()


def test_sessions_list_client_metadata_and_current_flag(env: Env) -> None:
    env.member(
        "ada@example.com"
    )  # invitation acceptance: session 1 (testclient, no IP)
    laptop = device()
    phone = device("2001:db8:aa:bb::1", "Phone\x00Browser")
    access = sign_in(laptop, "ada@example.com")["access_token"]
    sign_in(phone, "ada@example.com")

    listed = sessions(env, access)
    assert len(listed) == 3
    by_ip = {s["ip_prefix"]: s for s in listed}
    assert (
        by_ip["203.0.113.0/24"]["user_agent"] == UA
        and by_ip["203.0.113.0/24"]["current"]
    )
    assert by_ip["2001:db8:aa::/48"]["user_agent"] == "PhoneBrowser"
    assert sum(s["current"] for s in listed) == 1
    assert "203.0.113.7" not in str(listed)  # never the full address
    assert {"id", "created_at", "last_used_at", "expires_at"} <= set(listed[0])

    # A refresh records the client again (last seen).
    moved = device("198.51.100.20")
    moved.cookies.set("bi_refresh", laptop.cookies["bi_refresh"])
    assert moved.post("/api/v1/auth/refresh", headers=CSRF).status_code == 200
    assert "198.51.100.0/24" in {s["ip_prefix"] for s in sessions(env, access)}


def test_revoke_one_session_ends_it_immediately(env: Env) -> None:
    env.member("ada@example.com")
    laptop, phone = device(), device("192.0.2.1")
    access = sign_in(laptop, "ada@example.com")["access_token"]
    phone_access = sign_in(phone, "ada@example.com")["access_token"]
    phone_id = next(s["id"] for s in sessions(env, phone_access) if s["current"])

    revoked = env.client.delete(
        f"/api/v1/auth/sessions/{phone_id}", headers=bearer(access)
    )
    assert revoked.status_code == 204
    assert (
        env.client.get("/api/v1/projects", headers=bearer(phone_access)).status_code
        == 401
    )
    assert phone.post("/api/v1/auth/refresh", headers=CSRF).status_code == 401
    assert env.client.get("/api/v1/projects", headers=bearer(access)).status_code == 200
    assert (
        env.client.delete(
            f"/api/v1/auth/sessions/{phone_id}", headers=bearer(access)
        ).status_code
        == 404
    )
    assert (
        env.client.delete(
            "/api/v1/auth/sessions/not-a-uuid", headers=bearer(access)
        ).status_code
        == 404
    )
    events = [
        r for r in env.audit_rows(env.tenants.a) if r["action"] == "auth.session_revoke"
    ]
    assert len(events) == 1 and events[0]["details"]["session_id"] == phone_id


def test_users_cannot_revoke_someone_elses_session(env: Env) -> None:
    env.member("ada@example.com")
    env.member("bob@example.com")
    ada = sign_in(device(), "ada@example.com")["access_token"]
    bob = sign_in(device("192.0.2.9"), "bob@example.com")["access_token"]
    bob_session = sessions(env, bob)[0]["id"]
    assert (
        env.client.delete(
            f"/api/v1/auth/sessions/{bob_session}", headers=bearer(ada)
        ).status_code
        == 404
    )
    assert env.client.get("/api/v1/projects", headers=bearer(bob)).status_code == 200


def test_revoke_others_keeps_the_current_session(env: Env) -> None:
    env.member("ada@example.com")
    laptop = device()
    access = sign_in(laptop, "ada@example.com")["access_token"]
    other = sign_in(device("192.0.2.1"), "ada@example.com")["access_token"]
    response = env.client.post(
        "/api/v1/auth/sessions/revoke-others", headers=bearer(access)
    )
    assert response.status_code == 200 and response.json() == {
        "revoked": 2
    }  # + the invitation session
    assert [s["current"] for s in sessions(env, access)] == [True]
    assert env.client.get("/api/v1/projects", headers=bearer(other)).status_code == 401
    assert laptop.post("/api/v1/auth/refresh", headers=CSRF).status_code == 200


def test_session_routes_need_a_local_identity(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert env.client.get("/api/v1/auth/sessions").status_code == 401
    assert (
        env.client.get("/api/v1/auth/sessions", headers=env.admin_a).status_code == 403
    )  # OIDC user
    from backend.core.config import settings

    monkeypatch.setattr(settings, "LOCAL_AUTH_ENABLED", False)
    assert (
        env.client.get("/api/v1/auth/sessions", headers=env.admin_a).status_code == 404
    )


def test_tenant_admin_lists_and_revokes_member_sessions(env: Env) -> None:
    member = env.member("ada@example.com")
    user_id = member["user"]["id"]
    access = sign_in(device(), "ada@example.com")["access_token"]
    base = f"/api/v1/admin/users/{user_id}/sessions"

    listed = env.client.get(base, headers=env.admin_a)
    assert listed.status_code == 200 and len(listed.json()) == 2
    assert not any(s["current"] for s in listed.json())
    # Another tenant's admin does not see this user; members cannot use the admin API.
    assert env.client.get(base, headers=env.admin_b).status_code == 404
    assert env.client.post(f"{base}/revoke", headers=env.admin_b).status_code == 404
    assert env.client.get(base, headers=bearer(access)).status_code == 403
    assert (
        env.client.get(
            f"/api/v1/admin/users/{uuid.uuid4()}/sessions", headers=env.admin_a
        ).status_code
        == 404
    )

    one = listed.json()[0]["id"]
    assert (
        env.client.post(
            f"{base}/revoke",
            json={"session_id": str(uuid.uuid4())},
            headers=env.admin_a,
        ).status_code
        == 404
    )
    single = env.client.post(
        f"{base}/revoke", json={"session_id": one}, headers=env.admin_a
    )
    assert single.status_code == 200 and single.json() == {"revoked": 1}
    everything = env.client.post(f"{base}/revoke", headers=env.admin_a)
    assert everything.json() == {"revoked": 1}
    assert env.client.get("/api/v1/projects", headers=bearer(access)).status_code == 401
    assert env.client.get(base, headers=env.admin_a).json() == []

    events = [
        r["details"]
        for r in env.audit_rows(env.tenants.a)
        if r["action"] == "tenant.manage_users"
        and r["details"].get("change") == "revoke_sessions"
    ]
    assert [(e["session_id"], e["revoked"]) for e in events] == [(one, 1), ("all", 1)]


# --------------------------------------------------------------------------- housekeeping


def test_purge_deletes_dead_credentials_and_invitations(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.member("ada@example.com")
    sign_in(device(), "ada@example.com")
    live = sign_in(device("192.0.2.1"), "ada@example.com")["access_token"]
    env.client.post(
        "/api/v1/auth/password/reset-request",
        json={"email": "ada@example.com"},
        headers=CSRF,
    )
    env.invite("pending@example.com")
    env.invite("revoked@example.com")
    invitations = env.client.get(
        "/api/v1/admin/invitations", headers=env.admin_a
    ).json()
    revoked_id = next(
        i["id"] for i in invitations if i["email"] == "revoked@example.com"
    )
    assert (
        env.client.delete(
            f"/api/v1/admin/invitations/{revoked_id}", headers=env.admin_a
        ).status_code
        == 204
    )

    live_id = sessions(env, live)[0]["id"]
    with env.owner() as conn:
        # Long-dead: the invitation session revoked, one session past its lifetime, the reset
        # token expired; the revoked and the accepted invitations finished long ago.
        families = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM refresh_token_families ORDER BY created_at"
            ).fetchall()
        ]
        conn.execute(
            "UPDATE refresh_token_families SET revoked_at = now() - interval '30 days', revoked_reason = 'logout' WHERE id = %s",
            (families[0],),
        )
        conn.execute(
            "UPDATE refresh_token_families SET expires_at = now() - interval '30 days' WHERE id = %s",
            (families[1],),
        )
        conn.execute(
            "UPDATE password_reset_tokens SET expires_at = now() - interval '30 days'"
        )
        with tenant_tx(conn, env.tenants.a):
            conn.execute(
                "UPDATE tenant_invitations SET revoked_at = now() - interval '30 days', accepted_at = "
                "CASE WHEN accepted_at IS NULL THEN NULL ELSE now() - interval '30 days' END "
                "WHERE accepted_at IS NOT NULL OR revoked_at IS NOT NULL"
            )

    # Another process holds the lock: the purge is skipped.
    with get_connection(env.db.app_url) as holder:
        holder.execute(
            "SELECT pg_advisory_lock(%s)", (auth_housekeeping.PURGE_LOCK_KEY,)
        )
        assert auth_housekeeping.purge(env.db.app_url) is None

    assert auth_maintenance.main(["--database-url", env.db.app_url, "purge"]) == 0
    out = capsys.readouterr().out
    assert (
        "Deleted 2 session(s)" in out
        and "1 reset token(s)" in out
        and "2 invitation(s)" in out
    )
    with env.owner() as conn:
        assert [
            r["id"]
            for r in conn.execute("SELECT id FROM refresh_token_families").fetchall()
        ] == [uuid.UUID(live_id)]
        assert (
            conn.execute("SELECT count(*) AS n FROM password_reset_tokens").fetchone()[
                "n"
            ]
            == 0
        )
    assert [
        i["email"]
        for i in env.client.get("/api/v1/admin/invitations", headers=env.admin_a).json()
    ] == ["pending@example.com"]
    assert env.client.get("/api/v1/projects", headers=bearer(live)).status_code == 200

    # Nothing else is old enough; retention 0 still keeps live records.
    again = auth_housekeeping.purge(env.db.app_url, retention_days=0)
    assert again is not None and again.sessions == 0 and again.invitations == 0
    assert env.client.get("/api/v1/projects", headers=bearer(live)).status_code == 200
    assert (
        auth_maintenance.main(
            ["--database-url", env.db.app_url, "purge", "--retention-days", "-1"]
        )
        == 1
    )
