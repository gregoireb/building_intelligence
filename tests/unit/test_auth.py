"""Unit tests for OIDC token validation and claim mapping."""

from __future__ import annotations

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.security import HTTPAuthorizationCredentials

from backend.api.dependencies import get_current_user
from backend.core import auth
from backend.core.auth import (
    AuthError,
    AuthProviderError,
    OIDCTokenValidator,
    get_token_validator,
    user_from_claims,
)
from backend.core.config import Settings, settings
from tests.conftest import TEST_OIDC_AUDIENCE, TEST_OIDC_ISSUER, TEST_OIDC_JWKS_URL, FakeOIDCProvider


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def test_valid_token_returns_claims(oidc_provider: FakeOIDCProvider) -> None:
    claims = get_token_validator().validate(oidc_provider.token())

    assert claims["sub"] == "user-123"
    assert claims["aud"] == TEST_OIDC_AUDIENCE


def test_jwks_is_cached_across_validations(oidc_provider: FakeOIDCProvider) -> None:
    validator = get_token_validator()
    for _ in range(3):
        validator.validate(oidc_provider.token())

    assert oidc_provider.jwks_fetches == 1
    assert get_token_validator() is validator


def test_expired_token_is_rejected(oidc_provider: FakeOIDCProvider) -> None:
    past = int(time.time()) - 3600
    token = oidc_provider.token(iat=past - 300, exp=past)

    with pytest.raises(AuthError, match="expired"):
        get_token_validator().validate(token)


def test_wrong_audience_is_rejected(oidc_provider: FakeOIDCProvider) -> None:
    with pytest.raises(AuthError, match="audience"):
        get_token_validator().validate(oidc_provider.token(aud="another-api"))


def test_wrong_issuer_is_rejected(oidc_provider: FakeOIDCProvider) -> None:
    with pytest.raises(AuthError, match="issuer"):
        get_token_validator().validate(oidc_provider.token(iss="https://evil.test/realms/x"))


@pytest.mark.parametrize("claim", ["exp", "aud", "iss", "sub"])
def test_token_missing_required_claim_is_rejected(
    oidc_provider: FakeOIDCProvider, claim: str
) -> None:
    with pytest.raises(AuthError):
        get_token_validator().validate(oidc_provider.token(**{claim: None}))


def test_token_signed_by_another_key_is_rejected(oidc_provider: FakeOIDCProvider) -> None:
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    with pytest.raises(AuthError, match="Invalid token"):
        get_token_validator().validate(oidc_provider.token(private_key=other_key))


def test_unknown_kid_refreshes_jwks_once_then_rejects(oidc_provider: FakeOIDCProvider) -> None:
    validator = get_token_validator()
    validator.validate(oidc_provider.token())

    with pytest.raises(AuthError, match="signing key"):
        validator.validate(oidc_provider.token(kid="rotated-away"))
    assert oidc_provider.jwks_fetches == 2


def test_symmetric_algorithm_is_rejected(oidc_provider: FakeOIDCProvider) -> None:
    now = int(time.time())
    token = jwt.encode(
        {"iss": TEST_OIDC_ISSUER, "aud": TEST_OIDC_AUDIENCE, "sub": "x", "exp": now + 60},
        "a-shared-secret-that-is-long-enough-for-hs256",
        algorithm="HS256",
    )

    with pytest.raises(AuthError, match="algorithm"):
        get_token_validator().validate(token)


def test_malformed_token_is_rejected(oidc_provider: FakeOIDCProvider) -> None:
    with pytest.raises(AuthError, match="Malformed"):
        get_token_validator().validate("not-a-jwt")


def test_jwks_url_is_discovered_from_issuer(
    oidc_provider: FakeOIDCProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested: list[str] = []

    def _fake_fetch_json(url: str, timeout: int) -> dict:
        requested.append(url)
        return {"issuer": TEST_OIDC_ISSUER, "jwks_uri": TEST_OIDC_JWKS_URL}

    monkeypatch.setattr(auth, "_fetch_json", _fake_fetch_json)
    validator = OIDCTokenValidator(TEST_OIDC_ISSUER, [TEST_OIDC_AUDIENCE])

    assert validator.validate(oidc_provider.token())["sub"] == "user-123"
    assert requested == [f"{TEST_OIDC_ISSUER}/.well-known/openid-configuration"]


def test_unreachable_discovery_is_a_provider_error(
    oidc_provider: FakeOIDCProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _failing_fetch_json(url: str, timeout: int) -> dict:
        raise OSError("connection refused")

    monkeypatch.setattr(auth, "_fetch_json", _failing_fetch_json)
    validator = OIDCTokenValidator(TEST_OIDC_ISSUER, [TEST_OIDC_AUDIENCE])

    with pytest.raises(AuthProviderError):
        validator.validate(oidc_provider.token())


def test_dependency_returns_user_for_valid_token(oidc_provider: FakeOIDCProvider) -> None:
    user = get_current_user(_bearer(oidc_provider.token()))

    assert user.sub == "user-123"
    assert user.email == "inspector@example.com"
    assert user.name == "Ada Inspector"
    assert user.issuer == TEST_OIDC_ISSUER


@pytest.mark.parametrize("credentials", [None, "expired", "wrong-aud", "wrong-iss"])
def test_dependency_raises_401(oidc_provider: FakeOIDCProvider, credentials: str | None) -> None:
    from fastapi import HTTPException

    past = int(time.time()) - 3600
    tokens = {
        "expired": oidc_provider.token(iat=past - 300, exp=past),
        "wrong-aud": oidc_provider.token(aud="another-api"),
        "wrong-iss": oidc_provider.token(iss="https://evil.test"),
    }
    header = _bearer(tokens[credentials]) if credentials else None

    with pytest.raises(HTTPException) as exc_info:
        get_current_user(header)
    assert exc_info.value.status_code == 401
    assert exc_info.value.headers["WWW-Authenticate"].startswith("Bearer")


def test_dependency_returns_dev_user_when_auth_disabled() -> None:
    assert settings.AUTH_ENABLED is False
    user = get_current_user(None)

    assert user.sub == settings.AUTH_DEV_USER_SUB
    assert user.email == settings.AUTH_DEV_USER_EMAIL


def test_keycloak_claims_are_mapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OIDC_CLIENT_ID", "bi-frontend")
    user = user_from_claims(
        {
            "iss": "https://kc.test/realms/acme",
            "sub": "kc-1",
            "email": "a@acme.test",
            "name": "A",
            "preferred_username": "alice",
            "realm_access": {"roles": ["inspector", "offline_access"]},
            "resource_access": {
                "bi-frontend": {"roles": ["asset-manager"]},
                "account": {"roles": ["manage-account"]},
            },
            "groups": ["/acme/inspectors"],
            "organization": {"acme": {"id": "org-uuid"}},
        }
    )

    assert user.roles == ["inspector", "offline_access", "asset-manager"]
    assert user.groups == ["/acme/inspectors"]
    assert user.tenant_id == "acme"
    assert user.preferred_username == "alice"
    assert "claims" not in user.model_dump()


def test_entra_claims_are_mapped() -> None:
    user = user_from_claims(
        {
            "iss": "https://login.microsoftonline.com/tenant-guid/v2.0",
            "sub": "entra-sub",
            "oid": "object-id",
            "tid": "tenant-guid",
            "upn": "bob@contoso.test",
            "name": "Bob",
            "roles": ["Inspector"],
            "groups": ["group-guid"],
        }
    )

    assert user.email == "bob@contoso.test"
    assert user.roles == ["Inspector"]
    assert user.groups == ["group-guid"]
    assert user.tenant_id == "tenant-guid"
    assert user.claims["oid"] == "object-id"


def test_configured_claim_paths_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OIDC_ROLES_CLAIM", "app.permissions")
    monkeypatch.setattr(settings, "OIDC_TENANT_CLAIM", "custom_org")
    user = user_from_claims(
        {"sub": "s", "roles": ["ignored"], "app": {"permissions": ["read"]}, "custom_org": "o1"}
    )

    assert user.roles == ["read"]
    assert user.tenant_id == "o1"


def test_settings_require_issuer_and_audience_when_enabled() -> None:
    with pytest.raises(ValueError, match="OIDC_ISSUER_URL, OIDC_AUDIENCE"):
        Settings(_env_file=None, AUTH_ENABLED=True, OIDC_ISSUER_URL="", OIDC_AUDIENCE="")

    configured = Settings(
        _env_file=None,
        AUTH_ENABLED=True,
        OIDC_ISSUER_URL=TEST_OIDC_ISSUER,
        OIDC_AUDIENCE="api://bi, bi-frontend",
    )
    assert configured.OIDC_AUDIENCE == ["api://bi", "bi-frontend"]


def test_every_asserted_tenant_is_listed() -> None:
    """Several organizations: `tenant_ids` lists them all, `tenant_id` stays unset (ADR 0002)."""
    multi = user_from_claims({"sub": "s", "organization": {"acme": {}, "globex": {"id": "g"}}})
    listed = user_from_claims({"sub": "s", "organization": ["acme", "globex", "acme"]})
    single = user_from_claims({"sub": "s", "tid": "t-1"})
    none = user_from_claims({"sub": "s"})

    assert (multi.tenant_ids, multi.tenant_id) == (["acme", "globex"], None)
    assert listed.tenant_ids == ["acme", "globex"]
    assert (single.tenant_ids, single.tenant_id) == (["t-1"], "t-1")
    assert (none.tenant_ids, none.tenant_id) == ([], None)


def test_dev_user_has_dev_issuer_and_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.core.auth import DEV_ISSUER, dev_user

    monkeypatch.setattr(settings, "AUTH_DEV_ROLES", ["tenant_admin", "auditor"])
    user = dev_user()

    assert user.issuer == DEV_ISSUER
    assert user.roles == ["tenant_admin", "auditor"]
    assert user.tenant_ids == []
