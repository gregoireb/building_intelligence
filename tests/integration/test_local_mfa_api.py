"""MFA for local accounts end to end (ticket #209): TOTP enrolment, two-step login, replay and
attempt limits, recovery codes, disable, admin reset, tenant policy, secrets at rest, CLI."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend import tenants as tenants_cli
from backend.core import mfa
from backend.core.config import settings
from backend.core.rate_limit import reset_limiters
from backend.db.database import get_connection
from backend.main import app
from tests.conftest import FakeOIDCProvider, LocalAuth, SeededTenants, ThrowAwayDatabase
from tests.integration.test_local_auth_api import (
    CSRF,
    NEW_PASSWORD,
    PASSWORD,
    Env,
    bearer,
)

T0 = 1_800_000_000.0  # a fixed instant: codes are computed for known time steps


@pytest.fixture()
def env(
    empty_database: ThrowAwayDatabase,
    database_url: str,
    two_tenants: SeededTenants,
    oidc_provider: FakeOIDCProvider,
    local_auth: LocalAuth,
) -> Iterator[Env]:
    # Same setup as test_local_auth_api: https base URL so the Secure refresh cookie is sent.
    with TestClient(app, base_url="https://testserver") as client:
        yield Env(client, oidc_provider, local_auth, two_tenants, empty_database)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    clock = {"now": T0}
    monkeypatch.setattr(mfa, "_clock", lambda: clock["now"])
    return clock


def code_at(secret: str, offset: int = 0) -> str:
    """The TOTP code of the step `offset` steps after the fixed clock's step."""
    return mfa.totp_at_step(secret, mfa.current_step() + offset)


class Account:
    def __init__(self, env: Env, email: str, body: dict[str, Any]) -> None:
        self.env, self.email, self.token = env, email, body["access_token"]
        self.user_id = body["user"]["id"]
        self.secret = ""
        self.recovery_codes: list[str] = []

    @property
    def headers(self) -> dict[str, str]:
        return {**bearer(self.token), **CSRF}

    def enroll(self) -> None:
        started = self.env.client.post(
            "/api/v1/auth/mfa/enroll", json={"password": PASSWORD}, headers=self.headers
        )
        assert started.status_code == 200, started.text
        self.secret = started.json()["secret"]
        confirmed = self.env.client.post(
            "/api/v1/auth/mfa/enroll/confirm",
            json={"code": code_at(self.secret)},
            headers=self.headers,
        )
        assert confirmed.status_code == 200, confirmed.text
        self.token = confirmed.json()["access_token"]
        self.recovery_codes = confirmed.json()["recovery_codes"]


def account(
    env: Env, email: str = "ada@example.com", *, enrolled: bool = False
) -> Account:
    acc = Account(env, email, env.member(email))
    if enrolled:
        acc.enroll()
    return acc


def challenge(env: Env, email: str = "ada@example.com") -> str:
    response = env.login(email)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mfa_required"] is True and "access_token" not in body
    assert "set-cookie" not in response.headers  # no session before the second factor
    return body["mfa_token"]


def verify(env: Env, mfa_token: str, code: str):  # noqa: ANN201
    return env.client.post(
        "/api/v1/auth/login/mfa",
        json={"mfa_token": mfa_token, "code": code},
        headers=CSRF,
    )


# --------------------------------------------------------------------------- enrolment


def test_enrolment_requires_password_and_a_valid_code(env: Env) -> None:
    acc = account(env)
    status = env.client.get("/api/v1/auth/mfa", headers=acc.headers).json()
    assert status == {
        "enabled": False,
        "pending": False,
        "recovery_codes_remaining": 0,
        "session_verified": False,
        "required_by_tenants": [],
        "passkeys": 0,
    }
    wrong = env.client.post(
        "/api/v1/auth/mfa/enroll",
        json={"password": "not my password"},
        headers=acc.headers,
    )
    assert wrong.status_code == 400
    started = env.client.post(
        "/api/v1/auth/mfa/enroll", json={"password": PASSWORD}, headers=acc.headers
    )
    assert started.status_code == 200
    secret, uri = started.json()["secret"], started.json()["otpauth_uri"]
    assert (
        uri.startswith("otpauth://totp/")
        and f"secret={secret}" in uri
        and "ada%40example.com" in uri
    )
    assert (
        env.client.get("/api/v1/auth/mfa", headers=acc.headers).json()["pending"]
        is True
    )
    # Pending is not active: login still opens a session directly.
    assert "access_token" in env.login(acc.email).json()

    bad = env.client.post(
        "/api/v1/auth/mfa/enroll/confirm", json={"code": "000000"}, headers=acc.headers
    )
    assert (
        bad.status_code == 400 and bad.json()["detail"] == "Invalid verification code."
    )
    confirmed = env.client.post(
        "/api/v1/auth/mfa/enroll/confirm",
        json={"code": code_at(secret)},
        headers=acc.headers,
    )
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert len(body["recovery_codes"]) == settings.LOCAL_AUTH_MFA_RECOVERY_CODE_COUNT
    assert (
        body["amr"] == ["pwd", "otp", "mfa"]
        and "bi_refresh=" in confirmed.headers["set-cookie"]
    )
    # Every other session ended (including the one that enrolled).
    assert (
        env.client.get("/api/v1/projects", headers=bearer(acc.token)).status_code == 401
    )
    acc.token = body["access_token"]
    assert (
        env.client.get("/api/v1/projects", headers=bearer(acc.token)).status_code == 200
    )
    status = env.client.get("/api/v1/auth/mfa", headers=acc.headers).json()
    assert (
        status["enabled"]
        and status["session_verified"]
        and status["recovery_codes_remaining"] == 10
    )
    again = env.client.post(
        "/api/v1/auth/mfa/enroll", json={"password": PASSWORD}, headers=acc.headers
    )
    assert again.status_code == 409
    confirm_again = env.client.post(
        "/api/v1/auth/mfa/enroll/confirm",
        json={"code": code_at(secret, 1)},
        headers=acc.headers,
    )
    assert confirm_again.status_code == 409


def test_mfa_routes_need_a_local_session(env: Env) -> None:
    assert env.client.get("/api/v1/auth/mfa").status_code == 401
    assert (
        env.client.get("/api/v1/auth/mfa", headers=env.admin_a).status_code == 403
    )  # OIDC user
    acc = account(env)
    no_csrf = env.client.post(
        "/api/v1/auth/mfa/enroll",
        json={"password": PASSWORD},
        headers=bearer(acc.token),
    )
    assert no_csrf.status_code == 403


# --------------------------------------------------------------------------- two-step login


def test_login_is_two_step_and_codes_cannot_be_replayed(env: Env) -> None:
    acc = account(env, enrolled=True)  # enrolment used the current step
    token = challenge(env)
    assert (
        env.client.get("/api/v1/me", headers=bearer(token)).status_code == 401
    )  # not an access token
    replayed = verify(
        env, token, code_at(acc.secret)
    )  # the step the enrolment consumed
    assert (
        replayed.status_code == 401
        and replayed.json()["detail"] == "Invalid verification code."
    )
    assert verify(env, token, "123456").status_code == 401
    ok = verify(env, token, code_at(acc.secret, 1))
    assert ok.status_code == 200, ok.text
    assert (
        ok.json()["amr"] == ["pwd", "otp", "mfa"]
        and "bi_refresh=" in ok.headers["set-cookie"]
    )
    me = env.client.get("/api/v1/me/access", headers=bearer(ok.json()["access_token"]))
    assert me.status_code == 200
    # The challenge is single use; the same code is refused on a new challenge (replay), and so
    # is an older step.
    assert verify(env, token, code_at(acc.secret, 1)).status_code == 401
    assert verify(env, challenge(env), code_at(acc.secret, 1)).status_code == 401
    assert verify(env, challenge(env), code_at(acc.secret, -1)).status_code == 401


def test_refresh_keeps_the_session_methods(env: Env) -> None:
    acc = account(env, enrolled=True)
    verify(env, challenge(env), code_at(acc.secret, 1))
    refreshed = env.client.post("/api/v1/auth/refresh", headers=CSRF)
    assert refreshed.status_code == 200 and refreshed.json()["amr"] == [
        "pwd",
        "otp",
        "mfa",
    ]


def test_challenge_attempts_are_limited(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_LOCKOUT_THRESHOLD", 0)
    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS", 3)
    acc = account(env, enrolled=True)
    token = challenge(env)
    for _ in range(3):
        assert verify(env, token, "000000").status_code == 401
    assert verify(env, token, code_at(acc.secret, 1)).status_code == 401  # spent
    assert verify(env, challenge(env), code_at(acc.secret, 1)).status_code == 200


def test_challenge_expires(env: Env) -> None:
    acc = account(env, enrolled=True)
    token = challenge(env)
    with env.owner() as conn:
        conn.execute(
            "UPDATE local_mfa_challenges SET expires_at = now() - interval '1 second'"
        )
    assert verify(env, token, code_at(acc.secret, 1)).status_code == 401
    assert verify(env, "not-a-challenge", code_at(acc.secret, 1)).status_code == 401


def test_wrong_codes_count_towards_the_lockout(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_LOCKOUT_THRESHOLD", 3)
    acc = account(env, enrolled=True)
    # A correct password does not reset the counter of an MFA account.
    for _ in range(3):
        assert verify(env, challenge(env), "000000").status_code == 401
    assert env.login(acc.email).status_code == 401  # locked
    with env.owner() as conn:
        conn.execute(
            "UPDATE local_credentials SET locked_until = now() - interval '1 second'"
        )
    ok = verify(env, challenge(env), code_at(acc.secret, 1))
    assert ok.status_code == 200
    with env.owner() as conn:
        row = conn.execute("SELECT failed_attempts FROM local_credentials").fetchone()
    assert row["failed_attempts"] == 0  # cleared after the second factor


def test_second_factor_is_rate_limited_per_account(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_LOCKOUT_THRESHOLD", 0)
    acc = account(env, enrolled=True)
    reset_limiters()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_PER_MINUTE", 3)
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTH_PER_IP_PER_MINUTE", 100)
    try:
        tokens = [challenge(env) for _ in range(2)] + [challenge(env)]
        assert verify(env, tokens[0], "000000").status_code == 401
        assert verify(env, tokens[1], "000000").status_code == 401
        assert verify(env, tokens[2], "000000").status_code == 401
        limited = verify(env, tokens[2], code_at(acc.secret, 1))
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
    finally:
        reset_limiters()


# --------------------------------------------------------------------------- recovery codes


def test_recovery_codes_are_single_use(env: Env) -> None:
    acc = account(env, enrolled=True)
    code = acc.recovery_codes[0]
    ok = verify(env, challenge(env), code.upper().replace("-", " "))
    assert ok.status_code == 200 and ok.json()["amr"] == ["pwd", "mfa"]
    assert verify(env, challenge(env), code).status_code == 401
    status = env.client.get(
        "/api/v1/auth/mfa", headers={**bearer(ok.json()["access_token"])}
    ).json()
    assert status["recovery_codes_remaining"] == 9
    assert verify(env, challenge(env), "abcd-efgh-jkmn-pqrs").status_code == 401


def test_recovery_codes_can_be_regenerated_with_a_totp_code(env: Env) -> None:
    acc = account(env, enrolled=True)
    with_recovery = env.client.post(
        "/api/v1/auth/mfa/recovery-codes",
        json={"code": acc.recovery_codes[0]},
        headers=acc.headers,
    )
    assert with_recovery.status_code == 400
    fresh = env.client.post(
        "/api/v1/auth/mfa/recovery-codes",
        json={"code": code_at(acc.secret, 1)},
        headers=acc.headers,
    )
    assert fresh.status_code == 200
    new_codes = fresh.json()["recovery_codes"]
    assert len(new_codes) == 10 and not set(new_codes) & set(acc.recovery_codes)
    assert verify(env, challenge(env), acc.recovery_codes[1]).status_code == 401
    assert verify(env, challenge(env), new_codes[0]).status_code == 200


# --------------------------------------------------------------------------- disable, password change, invitations


def test_disable_requires_password_and_code(env: Env) -> None:
    acc = account(env, enrolled=True)
    wrong_password = env.client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": "wrong password!", "code": code_at(acc.secret, 1)},
        headers=acc.headers,
    )
    assert wrong_password.status_code == 400
    wrong_code = env.client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": PASSWORD, "code": "000000"},
        headers=acc.headers,
    )
    assert wrong_code.status_code == 400
    disabled = env.client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": PASSWORD, "code": code_at(acc.secret, 1)},
        headers=acc.headers,
    )
    assert disabled.status_code == 200 and disabled.json()["amr"] == ["pwd"]
    assert (
        env.client.get("/api/v1/projects", headers=bearer(acc.token)).status_code == 401
    )  # sessions ended
    assert "access_token" in env.login(acc.email).json()
    again = env.client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": PASSWORD, "code": "000000"},
        headers={**bearer(disabled.json()["access_token"]), **CSRF},
    )
    assert again.status_code == 409


def test_password_change_keeps_the_second_factor_of_the_session(env: Env) -> None:
    acc = account(env, enrolled=True)
    changed = env.client.post(
        "/api/v1/auth/password/change",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=acc.headers,
    )
    assert changed.status_code == 200 and changed.json()["amr"] == ["pwd", "otp", "mfa"]
    assert env.login(acc.email, NEW_PASSWORD).json()["mfa_required"] is True


def test_invitation_of_an_mfa_account_requires_the_second_factor(env: Env) -> None:
    acc = account(env, enrolled=True)
    accepted = env.accept(env.invite(acc.email, admin=env.admin_b))
    assert accepted.status_code == 200
    body = accepted.json()
    assert body["mfa_required"] is True and "access_token" not in body
    ok = verify(env, body["mfa_token"], code_at(acc.secret, 1))
    assert sorted(t["slug"] for t in ok.json()["tenants"]) == ["tenant-a", "tenant-b"]


# --------------------------------------------------------------------------- tenant policy


def test_tenant_policy_requires_mfa_for_local_accounts(env: Env) -> None:
    acc = account(env)
    assert (
        env.client.get("/api/v1/admin/security-policy", headers=env.admin_a).json()[
            "mfa_required"
        ]
        is False
    )
    put = env.client.put(
        "/api/v1/admin/security-policy",
        json={"mfa_required": True},
        headers=env.admin_a,
    )
    assert (
        put.status_code == 200
        and put.json()["mfa_required"] is True
        and put.json()["updated_by"]
    )

    refused = env.client.get("/api/v1/projects", headers=bearer(acc.token))
    assert (
        refused.status_code == 403
        and refused.json()["detail"]["error"] == "mfa_required"
    )
    assert env.client.get("/api/v1/me", headers=bearer(acc.token)).status_code == 200
    login = env.login(acc.email).json()
    assert login["mfa_enrollment_required"] is True and login["amr"] == ["pwd"]
    acc.token = login["access_token"]
    assert env.client.get("/api/v1/auth/mfa", headers=acc.headers).json()[
        "required_by_tenants"
    ] == ["tenant-a"]
    # OIDC users are not affected (their identity provider owns MFA).
    assert env.client.get("/api/v1/projects", headers=env.admin_a).status_code == 200

    acc.enroll()
    assert (
        env.client.get("/api/v1/projects", headers=bearer(acc.token)).status_code == 200
    )
    assert (
        env.client.post("/api/v1/auth/refresh", headers=CSRF).json()[
            "mfa_enrollment_required"
        ]
        is False
    )

    tenant = env.tenants.a
    rows = env.audit_rows(tenant)
    assert any(r["action"] == "tenant.security_policy" for r in rows)
    assert any(
        r["action"] == "tenant.access"
        and r["outcome"] == "denied"
        and r["details"].get("reason") == "mfa_required"
        for r in rows
    )


# --------------------------------------------------------------------------- admin reset


def test_tenant_admin_can_reset_a_members_mfa(env: Env) -> None:
    acc = account(env, enrolled=True)
    reset = env.client.delete(
        f"/api/v1/admin/users/{acc.user_id}/mfa", headers=env.admin_a
    )
    assert reset.status_code == 204, reset.text
    assert (
        env.client.get("/api/v1/projects", headers=bearer(acc.token)).status_code == 401
    )  # sessions ended
    assert "access_token" in env.login(acc.email).json()  # password only, enrol again
    rows = env.audit_rows(env.tenants.a)
    assert any(
        r["action"] == "tenant.manage_users"
        and r["details"].get("change") == "reset_mfa"
        and r["resource"] == f"user:{acc.user_id}"
        for r in rows
    )


def test_admin_reset_is_scoped(env: Env) -> None:
    acc = account(env, enrolled=True)
    # Admin of another tenant: not a member there.
    assert (
        env.client.delete(
            f"/api/v1/admin/users/{acc.user_id}/mfa", headers=env.admin_b
        ).status_code
        == 404
    )
    assert (
        env.client.delete(
            f"/api/v1/admin/users/{uuid.uuid4()}/mfa", headers=env.admin_a
        ).status_code
        == 404
    )
    # A member of several tenants: an operator must reset (no tenant admin can weaken another tenant).
    verify(
        env,
        env.accept(env.invite(acc.email, admin=env.admin_b)).json()["mfa_token"],
        code_at(acc.secret, 1),
    )
    assert (
        env.client.delete(
            f"/api/v1/admin/users/{acc.user_id}/mfa", headers=env.admin_a
        ).status_code
        == 409
    )
    member = env.client.get("/api/v1/me/access", headers=env.oidc("plain", "org-a"))
    assert member.status_code == 200
    assert (
        env.client.delete(
            f"/api/v1/admin/users/{acc.user_id}/mfa", headers=env.oidc("plain", "org-a")
        ).status_code
        == 403
    )


def test_local_admin_cannot_reset_own_mfa(env: Env) -> None:
    admin = account(env, "root@example.com", enrolled=False)
    env.client.patch(
        f"/api/v1/admin/users/{admin.user_id}",
        json={"tenant_role": "tenant_admin"},
        headers=env.admin_a,
    )
    own = env.client.delete(
        f"/api/v1/admin/users/{admin.user_id}/mfa", headers=bearer(admin.token)
    )
    assert own.status_code == 409


# --------------------------------------------------------------------------- storage and audit hygiene


def test_secrets_are_encrypted_and_private(env: Env) -> None:
    acc = account(env, enrolled=True)
    with env.owner() as conn:
        stored = conn.execute(
            "SELECT secret_ciphertext FROM local_mfa_totp"
        ).fetchone()["secret_ciphertext"]
        hashes = [
            bytes(r["code_hash"])
            for r in conn.execute(
                "SELECT code_hash FROM local_mfa_recovery_codes"
            ).fetchall()
        ]
    assert acc.secret not in stored and stored.startswith("v1.")
    assert mfa.recovery_code_hash(acc.recovery_codes[0]) in hashes
    with get_connection(env.db.app_url) as app:
        for table in (
            "local_mfa_totp",
            "local_mfa_recovery_codes",
            "local_mfa_challenges",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(f"SELECT * FROM {table}")


def test_audit_events_contain_no_mfa_secrets(env: Env) -> None:
    acc = account(env, enrolled=True)
    token = challenge(env)
    verify(env, token, "000000")
    verify(env, token, acc.recovery_codes[0])
    dump = json.dumps(
        [r["details"] for r in env.audit_rows(env.tenants.a)], default=str
    )
    for secret in (acc.secret, token, acc.recovery_codes[0], *acc.recovery_codes):
        assert secret not in dump
    actions = {r["action"] for r in env.audit_rows(env.tenants.a)}
    assert {
        "auth.mfa_enroll",
        "auth.mfa_challenge",
        "auth.mfa_verify",
        "auth.login",
    } <= actions


# --------------------------------------------------------------------------- CLI


def test_cli_resets_mfa_and_sets_the_policy(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    acc = account(env, enrolled=True)
    assert tenants_cli.main(["reset-local-mfa", "--email", acc.email]) == 0
    assert "removed" in capsys.readouterr().out
    assert "access_token" in env.login(acc.email).json()
    assert tenants_cli.main(["reset-local-mfa", "--email", "nobody@example.com"]) == 1

    assert tenants_cli.main(["mfa-policy", "tenant-a", "--required"]) == 0
    assert (
        env.client.get("/api/v1/admin/security-policy", headers=env.admin_a).json()[
            "mfa_required"
        ]
        is True
    )
    assert tenants_cli.main(["mfa-policy", "tenant-a", "--not-required"]) == 0
    assert (
        env.client.get("/api/v1/admin/security-policy", headers=env.admin_a).json()[
            "mfa_required"
        ]
        is False
    )
