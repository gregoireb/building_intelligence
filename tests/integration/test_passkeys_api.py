"""WebAuthn / passkeys as an additional second factor of local accounts: registration, login
with an assertion (`amr` hwk/swk), counters, removal, MFA disable and admin reset."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import uuid
from typing import Any

import cbor2
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from backend.core import passkeys
from backend.core.config import settings
from backend.db.database import get_connection
from tests.integration.test_local_auth_api import CSRF, PASSWORD, Env, bearer
from tests.integration import test_local_mfa_api
from tests.integration.test_local_mfa_api import Account, account, code_at

env = test_local_mfa_api.env  # the local-accounts environment fixture (https base URL)
fixed_clock = test_local_mfa_api.fixed_clock  # autouse: TOTP codes for known time steps

ORIGIN = "http://localhost:5173"
UP, UV, AT, BE, BS = 0x01, 0x04, 0x40, 0x08, 0x10


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class SoftAuthenticator:
    """A software WebAuthn authenticator (ES256, attestation `none`)."""

    def __init__(self, *, synced: bool = False, origin: str = ORIGIN) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(32)
        self.counter = 0
        self.synced = synced
        self.origin = origin

    def _flags(self, extra: int = 0) -> int:
        return UP | UV | extra | ((BE | BS) if self.synced else 0)

    def _cose_key(self) -> bytes:
        numbers = self.key.public_key().public_numbers()
        return cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
        )

    def _client_data(self, kind: str, challenge: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin}).encode()

    def create(self, options: dict[str, Any]) -> dict[str, Any]:
        rp_hash = hashlib.sha256(options["rp"]["id"].encode()).digest()
        attested = bytes(16) + struct.pack(">H", len(self.credential_id)) + self.credential_id + self._cose_key()
        auth_data = rp_hash + bytes([self._flags(AT)]) + struct.pack(">I", self.counter) + attested
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        client_data = self._client_data("webauthn.create", options["challenge"])
        return {
            "id": b64url(self.credential_id),
            "rawId": b64url(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64url(client_data),
                "attestationObject": b64url(attestation),
                "transports": ["internal", "hybrid", "not-a-transport"],
            },
            "clientExtensionResults": {},
        }

    def get(self, options: dict[str, Any], *, counter_step: int = 1) -> dict[str, Any]:
        self.counter += counter_step
        rp_hash = hashlib.sha256(options["rpId"].encode()).digest()
        auth_data = rp_hash + bytes([self._flags()]) + struct.pack(">I", self.counter)
        client_data = self._client_data("webauthn.get", options["challenge"])
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64url(self.credential_id),
            "rawId": b64url(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64url(client_data),
                "authenticatorData": b64url(auth_data),
                "signature": b64url(signature),
            },
            "clientExtensionResults": {},
        }


@pytest.fixture(autouse=True)
def relying_party(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_LINK_BASE_URL", ORIGIN)
    monkeypatch.setattr(settings, "LOCAL_AUTH_WEBAUTHN_RP_ID", "")
    monkeypatch.setattr(settings, "LOCAL_AUTH_WEBAUTHN_ORIGINS", [])


def register(env: Env, acc: Account, authenticator: SoftAuthenticator, name: str = "Laptop"):  # noqa: ANN201
    started = env.client.post(
        "/api/v1/auth/mfa/passkeys/register/options", json={"password": PASSWORD}, headers=acc.headers
    )
    assert started.status_code == 200, started.text
    body = started.json()
    return env.client.post(
        "/api/v1/auth/mfa/passkeys",
        json={
            "registration_token": body["registration_token"],
            "credential": authenticator.create(body["options"]),
            "name": name,
        },
        headers=acc.headers,
    )


def login_challenge(env: Env, email: str = "ada@example.com") -> dict[str, Any]:
    response = env.login(email)
    assert response.status_code == 200, response.text
    return response.json()


def passkey_login(env: Env, body: dict[str, Any], credential: dict[str, Any]):  # noqa: ANN201
    return env.client.post(
        "/api/v1/auth/login/webauthn",
        json={"mfa_token": body["mfa_token"], "credential": credential},
        headers=CSRF,
    )


def amr_of(token: str) -> list[str]:
    return jwt.decode(token, options={"verify_signature": False})["amr"]


def test_registration_needs_totp_and_the_password(env: Env) -> None:
    acc = account(env)
    refused = env.client.post(
        "/api/v1/auth/mfa/passkeys/register/options", json={"password": PASSWORD}, headers=acc.headers
    )
    assert refused.status_code == 409 and "authenticator app first" in refused.json()["detail"]
    acc.enroll()
    wrong = env.client.post(
        "/api/v1/auth/mfa/passkeys/register/options", json={"password": "nope"}, headers=acc.headers
    )
    assert wrong.status_code == 400
    options = env.client.post(
        "/api/v1/auth/mfa/passkeys/register/options", json={"password": PASSWORD}, headers=acc.headers
    ).json()["options"]
    assert options["rp"]["id"] == "localhost" and options["attestation"] == "none"
    assert options["user"]["name"] == "ada@example.com"
    assert b64url_decode(options["user"]["id"]) == uuid.UUID(acc.user_id).bytes


def test_register_list_and_sign_in_with_a_passkey(env: Env) -> None:
    acc = account(env, enrolled=True)
    authenticator = SoftAuthenticator()
    created = register(env, acc, authenticator)
    assert created.status_code == 201, created.text
    passkey = created.json()
    assert passkey["name"] == "Laptop" and passkey["backed_up"] is False
    assert passkey["transports"] == ["internal", "hybrid"]
    listed = env.client.get("/api/v1/auth/mfa/passkeys", headers=acc.headers).json()
    assert [p["id"] for p in listed] == [passkey["id"]]
    assert env.client.get("/api/v1/auth/mfa", headers=acc.headers).json()["passkeys"] == 1
    # Registering the same authenticator again is refused (excluded / unique credential id).
    again = register(env, acc, authenticator)
    assert again.status_code == 409

    body = login_challenge(env)
    assert body["methods"] == ["totp", "recovery_code", "webauthn"]
    options = body["webauthn_options"]
    assert [c["id"] for c in options["allowCredentials"]] == [b64url(authenticator.credential_id)]
    signed_in = passkey_login(env, body, authenticator.get(options))
    assert signed_in.status_code == 200, signed_in.text
    assert amr_of(signed_in.json()["access_token"]) == ["pwd", "hwk", "mfa"]
    assert env.client.get("/api/v1/projects", headers=bearer(signed_in.json()["access_token"])).status_code == 200
    assert env.client.get("/api/v1/auth/mfa/passkeys", headers=acc.headers).json()[0]["last_used_at"]

    # The challenge is single-use.
    assert passkey_login(env, body, authenticator.get(options)).status_code == 401


def test_synced_passkey_counts_as_software_key(env: Env) -> None:
    acc = account(env, enrolled=True)
    authenticator = SoftAuthenticator(synced=True)
    assert register(env, acc, authenticator).json()["backed_up"] is True
    body = login_challenge(env)
    signed_in = passkey_login(env, body, authenticator.get(body["webauthn_options"]))
    assert amr_of(signed_in.json()["access_token"]) == ["pwd", "swk", "mfa"]


def test_invalid_assertions_are_refused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_LOCKOUT_THRESHOLD", 50)  # wrong assertions count too
    acc = account(env, enrolled=True)
    authenticator = SoftAuthenticator()
    register(env, acc, authenticator)

    body = login_challenge(env)
    # Unknown credential, another origin, a challenge of another login, a tampered signature.
    stranger = SoftAuthenticator()
    assert passkey_login(env, body, stranger.get(body["webauthn_options"])).status_code == 401
    phished = SoftAuthenticator(origin="https://evil.example")
    phished.key, phished.credential_id = authenticator.key, authenticator.credential_id
    assert passkey_login(env, body, phished.get(body["webauthn_options"])).status_code == 401
    other = login_challenge(env)
    assert passkey_login(env, body, authenticator.get(other["webauthn_options"])).status_code == 401
    tampered = authenticator.get(body["webauthn_options"])
    tampered["response"]["signature"] = b64url(b"\x30\x06\x02\x01\x01\x02\x01\x01")
    assert passkey_login(env, body, tampered).status_code == 401
    assert passkey_login(env, body, {"id": "%%%"}).status_code == 401
    # Wrong attempts count on the challenge (LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS = 5): spent.
    assert passkey_login(env, body, authenticator.get(body["webauthn_options"])).status_code == 401

    # A counter that goes backwards (cloned authenticator) is refused.
    fresh = login_challenge(env)
    assert passkey_login(env, fresh, authenticator.get(fresh["webauthn_options"], counter_step=5)).status_code == 200
    authenticator.counter -= 3
    later = login_challenge(env)
    assert passkey_login(env, later, authenticator.get(later["webauthn_options"])).status_code == 401


def test_expired_or_foreign_registration_token_is_refused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    acc = account(env, enrolled=True)
    bob = account(env, "bob@example.com", enrolled=True)
    started = env.client.post(
        "/api/v1/auth/mfa/passkeys/register/options", json={"password": PASSWORD}, headers=acc.headers
    ).json()
    credential = SoftAuthenticator().create(started["options"])
    # Bob cannot use Ada's registration token (sealed with her user id).
    stolen = env.client.post(
        "/api/v1/auth/mfa/passkeys",
        json={"registration_token": started["registration_token"], "credential": credential},
        headers=bob.headers,
    )
    assert stolen.status_code == 400
    monkeypatch.setattr(passkeys.time, "time", lambda: 4_000_000_000.0)
    expired = env.client.post(
        "/api/v1/auth/mfa/passkeys",
        json={"registration_token": started["registration_token"], "credential": credential},
        headers=acc.headers,
    )
    assert expired.status_code == 400 and "expired" in expired.json()["detail"]


def test_remove_a_passkey_needs_the_password(env: Env) -> None:
    acc = account(env, enrolled=True)
    passkey_id = register(env, acc, SoftAuthenticator()).json()["id"]
    bob = account(env, "bob@example.com", enrolled=True)
    url = f"/api/v1/auth/mfa/passkeys/{passkey_id}"
    assert env.client.request("DELETE", url, json={"password": PASSWORD}, headers=bob.headers).status_code == 404
    assert env.client.request("DELETE", url, json={"password": "nope"}, headers=acc.headers).status_code == 400
    assert env.client.request("DELETE", url, json={"password": PASSWORD}, headers=acc.headers).status_code == 204
    assert env.client.get("/api/v1/auth/mfa/passkeys", headers=acc.headers).json() == []
    assert login_challenge(env)["methods"] == ["totp", "recovery_code"]


def test_wrong_assertions_count_towards_the_lockout(env: Env) -> None:
    acc = account(env, enrolled=True)
    register(env, acc, SoftAuthenticator())
    stranger = SoftAuthenticator()
    for _ in range(settings.LOCAL_AUTH_LOCKOUT_THRESHOLD):
        body = login_challenge(env)
        assert passkey_login(env, body, stranger.get(body["webauthn_options"])).status_code == 401
    assert env.login("ada@example.com").status_code == 401  # locked


def test_disabling_mfa_and_admin_reset_remove_passkeys(env: Env) -> None:
    acc = account(env, enrolled=True)
    register(env, acc, SoftAuthenticator())
    disabled = env.client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": PASSWORD, "code": code_at(acc.secret, 1)},
        headers=acc.headers,
    )
    assert disabled.status_code == 200, disabled.text
    with env.owner() as conn:
        assert conn.execute("SELECT count(*) AS n FROM local_webauthn_credentials").fetchone()["n"] == 0

    bob = account(env, "bob@example.com", enrolled=True)
    register(env, bob, SoftAuthenticator())
    reset = env.client.delete(f"/api/v1/admin/users/{bob.user_id}/mfa", headers=env.admin_a)
    assert reset.status_code == 204, reset.text
    with env.owner() as conn:
        assert conn.execute("SELECT count(*) AS n FROM local_webauthn_credentials").fetchone()["n"] == 0
    assert "mfa_token" not in env.login("bob@example.com").json()


def test_auth_config_lists_passkeys_and_they_can_be_turned_off(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "webauthn" in env.client.get("/api/v1/auth/config").json()["mfa_methods"]
    acc = account(env, enrolled=True)
    authenticator = SoftAuthenticator()
    register(env, acc, authenticator)
    body = login_challenge(env)
    monkeypatch.setattr(settings, "LOCAL_AUTH_WEBAUTHN_ENABLED", False)
    assert "webauthn" not in env.client.get("/api/v1/auth/config").json()["mfa_methods"]
    assert passkey_login(env, body, authenticator.get(body["webauthn_options"])).status_code == 401
    assert login_challenge(env)["methods"] == ["totp", "recovery_code"]


def test_runtime_role_cannot_read_passkeys(env: Env) -> None:
    with get_connection(env.db.app_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM local_webauthn_credentials")


def test_challenge_derivation_is_bound_to_the_token() -> None:
    assert passkeys.login_challenge("a") != passkeys.login_challenge("b")
    assert len(passkeys.login_challenge("a")) == 32
