"""Backend-issued access tokens: keys, JWKS, validation, and coexistence with the OIDC issuer."""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from fastapi.testclient import TestClient

from backend.core.auth import AuthError
from backend.core.config import Settings, settings
from backend.core.local_tokens import (
    LocalKeyError,
    LocalKeyRing,
    LocalTokenValidator,
    build_keyring,
    get_keyring,
    issue_access_token,
    make_local_key,
    reset_keyring,
)
from backend.core.startup_checks import find_security_problems
from backend.core.tokens import authenticate_token
from tests.conftest import TEST_LOCAL_AUDIENCE, TEST_LOCAL_ISSUER, TEST_OIDC_ISSUER, FakeOIDCProvider, LocalAuth

USER_ID = uuid.uuid4()
SESSION_ID = uuid.uuid4()
TENANT_ID = str(uuid.uuid4())


def _issue(**kwargs) -> str:  # noqa: ANN003
    defaults = {"user_id": USER_ID, "session_id": SESSION_ID, "tenant_ids": [TENANT_ID], "email": "ada@example.com"}
    return issue_access_token(**{**defaults, **kwargs}).token


def _forge(key, claims: dict | None = None, *, alg: str = "EdDSA", headers: dict | None = None) -> str:  # noqa: ANN001
    now = int(time.time())
    payload = {
        "iss": TEST_LOCAL_ISSUER,
        "aud": TEST_LOCAL_AUDIENCE,
        "sub": str(USER_ID),
        "sid": str(SESSION_ID),
        "jti": "x",
        "iat": now,
        "exp": now + 300,
        "tenants": [TENANT_ID],
    }
    for name, value in (claims or {}).items():
        if value is None:
            payload.pop(name, None)
        else:
            payload[name] = value
    header = {"typ": "at+jwt", "kid": get_keyring().signing.kid, **(headers or {})}
    return jwt.encode(payload, key, algorithm=alg, headers=header)


def test_issued_token_has_the_documented_claims(local_auth: LocalAuth) -> None:
    token = _issue(name="Ada")
    header = jwt.get_unverified_header(token)
    assert header == {"alg": "EdDSA", "typ": "at+jwt", "kid": get_keyring().signing.kid}
    claims = LocalTokenValidator().validate(token)
    assert claims["iss"] == TEST_LOCAL_ISSUER and claims["aud"] == TEST_LOCAL_AUDIENCE
    assert claims["sub"] == str(USER_ID) and claims["sid"] == str(SESSION_ID)
    assert claims["tenants"] == [TENANT_ID] and claims["amr"] == ["pwd"]
    assert claims["exp"] - claims["iat"] == settings.LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS <= 900
    assert len(claims["jti"]) == 32

    user = authenticate_token(token)
    assert (user.sub, user.auth_method, user.issuer) == (str(USER_ID), "local", TEST_LOCAL_ISSUER)
    assert user.tenant_ids == [TENANT_ID] and user.email == "ada@example.com" and user.roles == []


@pytest.mark.parametrize(
    ("claims", "message"),
    [
        ({"iss": "https://evil.test"}, "issuer"),
        ({"aud": "another-api"}, "audience"),
        ({"exp": int(time.time()) - 3600, "iat": int(time.time()) - 4000}, "expired"),
        ({"sid": None}, "Invalid"),
        ({"jti": None}, "Invalid"),
        ({"sub": "not-a-uuid"}, "Invalid"),
    ],
)
def test_local_validator_rejects_bad_claims(local_auth: LocalAuth, claims: dict, message: str) -> None:
    with pytest.raises(AuthError, match=message):
        LocalTokenValidator().validate(_forge(local_auth.private_key, claims))


def test_local_validator_is_strict_on_header(local_auth: LocalAuth) -> None:
    validator = LocalTokenValidator()
    with pytest.raises(AuthError, match="type"):
        validator.validate(_forge(local_auth.private_key, headers={"typ": "JWT"}))
    with pytest.raises(AuthError, match="key not found"):
        validator.validate(_forge(local_auth.private_key, headers={"kid": "unknown"}))
    with pytest.raises(AuthError, match="Invalid"):  # right kid, other key: bad signature
        validator.validate(_forge(ed25519.Ed25519PrivateKey.generate()))
    # Algorithm confusion: HS256 keyed with the public key bytes, or no signature at all.
    public_pem = get_keyring().signing.public_key.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    with pytest.raises(AuthError, match="algorithm"):
        validator.validate(_forge(public_pem, alg="HS256"))
    unsigned = jwt.encode({"iss": TEST_LOCAL_ISSUER}, None, algorithm="none", headers={"typ": "at+jwt", "kid": get_keyring().signing.kid})
    with pytest.raises(AuthError):
        validator.validate(unsigned)


def test_key_rotation_and_jwks(local_auth: LocalAuth, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_token = _issue()
    old_kid = get_keyring().signing.kid
    old_public = tmp_path / "old.pub.pem"
    old_public.write_bytes(
        local_auth.private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    new_pem = tmp_path / "new.pem"
    new_pem.write_bytes(
        new_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNING_KEY_FILE", str(new_pem))
    monkeypatch.setattr(settings, "LOCAL_AUTH_VERIFICATION_KEY_FILES", [str(old_public)])
    reset_keyring()

    ring = get_keyring()
    assert ring.signing.alg == "RS256" and ring.signing.kid != old_kid and not ring.ephemeral
    new_token = _issue()
    assert jwt.get_unverified_header(new_token)["alg"] == "RS256"
    for token in (old_token, new_token):  # tokens of the previous key stay valid until it is removed
        assert authenticate_token(token).sub == str(USER_ID)

    # No `with`: the lifespan (database checks) is not needed for this route.
    jwks = TestClient(app_module().app).get("/.well-known/jwks.json").json()
    assert {key["kid"] for key in jwks["keys"]} == {old_kid, ring.signing.kid}
    assert all("d" not in key and "p" not in key for key in jwks["keys"])  # public members only
    by_kid = {key["kid"]: key for key in jwks["keys"]}
    assert by_kid[old_kid]["kty"] == "OKP" and by_kid[ring.signing.kid]["kty"] == "RSA"

    monkeypatch.setattr(settings, "LOCAL_AUTH_VERIFICATION_KEY_FILES", [])
    reset_keyring()
    with pytest.raises(AuthError, match="key not found"):
        authenticate_token(old_token)


def app_module():  # noqa: ANN201 - lazy import (the app reads settings at import time)
    import backend.main

    return backend.main


def test_kid_is_the_rfc7638_thumbprint() -> None:
    # RFC 8037 appendix A.3 test vector (Ed25519 public key thumbprint).
    jwk = {"crv": "Ed25519", "kty": "OKP", "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"}
    public = ed25519.Ed25519PublicKey.from_public_bytes(jwt.utils.base64url_decode(jwk["x"]))
    assert make_local_key(public).kid == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"


def test_keyring_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNING_KEY_FILE", "")
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNING_KEY", "")
    assert build_keyring().ephemeral  # dev/test only
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    with pytest.raises(LocalKeyError, match="required"):
        build_keyring()
    bad = tmp_path / "bad.pem"
    bad.write_text("not a key")
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNING_KEY_FILE", str(bad))
    with pytest.raises(LocalKeyError, match="PEM"):
        build_keyring()
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNING_KEY_FILE", "")
    monkeypatch.setattr(
        settings,
        "LOCAL_AUTH_SIGNING_KEY",
        weak.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
    )
    with pytest.raises(LocalKeyError, match="2048"):
        build_keyring()


# --------------------------------------------------------------------------- both issuers


def test_local_and_oidc_tokens_coexist(local_auth: LocalAuth, oidc_provider: FakeOIDCProvider) -> None:
    oidc_user = authenticate_token(oidc_provider.token(tid="org-a"))
    local_user = authenticate_token(_issue())
    assert (oidc_user.issuer, oidc_user.auth_method) == (TEST_OIDC_ISSUER, "oidc")
    assert (local_user.issuer, local_user.auth_method) == (TEST_LOCAL_ISSUER, "local")


def test_issuers_cannot_be_crossed(local_auth: LocalAuth, oidc_provider: FakeOIDCProvider) -> None:
    # Signed by the IdP but claiming the local issuer: the local key ring has no such key.
    with pytest.raises(AuthError):
        authenticate_token(oidc_provider.token(iss=TEST_LOCAL_ISSUER))
    # Signed locally but claiming the OIDC issuer: the IdP's JWKS has no such key / algorithm.
    with pytest.raises(AuthError):
        authenticate_token(_forge(local_auth.private_key, {"iss": TEST_OIDC_ISSUER}))
    with pytest.raises(AuthError, match="issuer"):
        authenticate_token(_forge(local_auth.private_key, {"iss": "https://unknown.test"}))
    with pytest.raises(AuthError, match="Malformed"):
        authenticate_token("not.a.jwt")


def test_local_tokens_rejected_when_local_auth_is_off(local_auth: LocalAuth, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _issue()
    monkeypatch.setattr(settings, "LOCAL_AUTH_ENABLED", False)
    with pytest.raises(AuthError, match="issuer"):
        authenticate_token(token)


def test_oidc_tokens_rejected_without_oidc(local_auth: LocalAuth, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = FakeOIDCProvider()
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", "")
    with pytest.raises(AuthError, match="issuer"):
        authenticate_token(provider.token())


def test_keyring_can_be_replaced(local_auth: LocalAuth) -> None:
    other = make_local_key(ed25519.Ed25519PrivateKey.generate())
    token = _issue()
    reset_keyring(LocalKeyRing(signing=other, keys={other.kid: other}))
    with pytest.raises(AuthError, match="key not found"):
        authenticate_token(token)


# --------------------------------------------------------------------------- settings


def _settings(**values) -> Settings:  # noqa: ANN003
    return Settings(_env_file=None, **values)


def test_settings_combinations() -> None:
    local_only = _settings(AUTH_ENABLED=True, LOCAL_AUTH_ENABLED=True)
    assert local_only.local_auth_enabled and not local_only.oidc_enabled
    with pytest.raises(ValueError, match="requires AUTH_ENABLED"):
        _settings(LOCAL_AUTH_ENABLED=True)
    with pytest.raises(ValueError, match="OIDC_AUDIENCE"):
        _settings(AUTH_ENABLED=True, LOCAL_AUTH_ENABLED=True, OIDC_ISSUER_URL="https://idp.test")
    with pytest.raises(ValueError, match="OIDC_ISSUER_URL"):
        _settings(AUTH_ENABLED=True)
    with pytest.raises(ValueError, match="differ"):
        _settings(
            AUTH_ENABLED=True, LOCAL_AUTH_ENABLED=True, OIDC_ISSUER_URL="https://x.test",
            OIDC_AUDIENCE="a", LOCAL_AUTH_ISSUER="https://x.test",
        )
    with pytest.raises(ValueError, match="LOCAL_AUTH_ENABLED"):
        _settings(AUTH_ENABLED=True, LOCAL_AUTH_ENABLED=True, CORS_ORIGINS="*")


def test_startup_checks_for_local_accounts(tmp_path: Path) -> None:
    insecure = _settings(
        ENVIRONMENT="prod", AUTH_ENABLED=True, LOCAL_AUTH_ENABLED=True, LOCAL_AUTH_ISSUER="http://api.example.com",
        LOCAL_AUTH_REFRESH_COOKIE_SECURE=False, LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS=3600,
        LOCAL_AUTH_PASSWORD_MIN_LENGTH=8,
    )
    problems = " ".join(find_security_problems(insecure))
    for setting in (
        "LOCAL_AUTH_SIGNING_KEY_FILE",
        "LOCAL_AUTH_ISSUER must be an https",
        "LOCAL_AUTH_REFRESH_COOKIE_SECURE",
        "LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS",
        "LOCAL_AUTH_PASSWORD_MIN_LENGTH",
        "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE",
    ):
        assert setting in problems
    secure = _settings(
        ENVIRONMENT="prod", AUTH_ENABLED=True, LOCAL_AUTH_ENABLED=True, LOCAL_AUTH_ISSUER="https://api.example.com",
        LOCAL_AUTH_SIGNING_KEY_FILE=str(tmp_path / "key.pem"), LOCAL_AUTH_NOTIFIER="none",
        LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE=str(tmp_path / "mfa.key"),
    )
    assert not [p for p in find_security_problems(secure) if "LOCAL_AUTH" in p]
