"""Provider-agnostic OIDC access-token validation and the authenticated user model.

Tokens are JWTs signed by the identity provider (Keycloak, Microsoft Entra ID, ...). The
signing keys are read from the issuer's JWKS endpoint, discovered from
`<issuer>/.well-known/openid-configuration` unless `OIDC_JWKS_URL` is set, and cached.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from functools import lru_cache
from typing import Any

import jwt
from pydantic import BaseModel, Field

from backend.core.config import settings

logger = logging.getLogger(__name__)

# Claims tried, in order, when OIDC_TENANT_CLAIM is not configured.
DEFAULT_TENANT_CLAIMS = ("tid", "tenant_id", "tenant", "org_id", "organization")
# Issuer of the fixed development identity (AUTH_ENABLED=false). Never a real token issuer.
DEV_ISSUER = "urn:building-intelligence:dev"


class CurrentUser(BaseModel):
    """Identity of the caller, built from validated token claims.

    This is the extension point for multi-tenancy and RBAC: authorization decisions should
    read `roles`, `groups` and `tenant_ids` from here rather than re-parsing tokens.

    `tenant_ids` lists every external tenant value asserted by the token (e.g. several Keycloak
    organizations); `tenant_id` is set only when there is exactly one. They are IdP values, not
    application tenants: `backend.core.tenant_resolution` maps them through `tenant_identities`.
    """

    sub: str
    email: str | None = None
    name: str | None = None
    preferred_username: str | None = None
    roles: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    tenant_id: str | None = None
    tenant_ids: list[str] = Field(default_factory=list)
    issuer: str | None = None
    # `oidc` (external identity provider), `local` (password account, backend-issued token) or
    # `dev` (AUTH_ENABLED=false).
    auth_method: str = "oidc"
    # Raw validated claims, available server-side only (not serialized in API responses).
    claims: dict[str, Any] = Field(default_factory=dict, exclude=True)


class AuthError(Exception):
    """Raised when a token is missing or invalid (maps to HTTP 401)."""


class AuthProviderError(Exception):
    """Raised when the identity provider metadata or keys cannot be fetched (HTTP 503)."""


def _fetch_json(url: str, timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


class OIDCTokenValidator:
    """Validate bearer access tokens issued by one OIDC issuer."""

    def __init__(
        self,
        issuer: str,
        audiences: list[str],
        *,
        jwks_url: str = "",
        algorithms: list[str] | None = None,
        jwks_cache_seconds: int = 3600,
        http_timeout_seconds: int = 5,
        leeway_seconds: int = 30,
    ) -> None:
        if not issuer:
            raise ValueError("An OIDC issuer is required.")
        if not audiences:
            raise ValueError("At least one OIDC audience is required.")
        self.issuer = issuer
        self.audiences = list(audiences)
        self.algorithms = list(algorithms or ["RS256"])
        self.leeway_seconds = leeway_seconds
        self._jwks_url = jwks_url
        self._jwks_cache_seconds = jwks_cache_seconds
        self._http_timeout_seconds = http_timeout_seconds
        self._jwk_client: jwt.PyJWKClient | None = None

    def _discover_jwks_url(self) -> str:
        discovery_url = f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"
        try:
            metadata = _fetch_json(discovery_url, self._http_timeout_seconds)
        except Exception as exc:  # noqa: BLE001 - any network/parse failure is a provider error
            raise AuthProviderError(f"Cannot fetch OIDC discovery document: {exc}") from exc
        jwks_uri = metadata.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri:
            raise AuthProviderError("OIDC discovery document has no jwks_uri.")
        return jwks_uri

    @property
    def jwk_client(self) -> jwt.PyJWKClient:
        """Lazily build the JWKS client; it caches the key set for `jwks_cache_seconds`."""
        if self._jwk_client is None:
            jwks_url = self._jwks_url or self._discover_jwks_url()
            self._jwk_client = jwt.PyJWKClient(
                jwks_url,
                cache_jwk_set=True,
                lifespan=self._jwks_cache_seconds,
                timeout=self._http_timeout_seconds,
            )
        return self._jwk_client

    def validate(self, token: str) -> dict[str, Any]:
        """Return the token claims, or raise AuthError / AuthProviderError."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("Malformed token.") from exc
        if header.get("alg") not in self.algorithms:
            raise AuthError("Token signing algorithm is not allowed.")

        try:
            # Unknown `kid` triggers one JWKS refresh inside PyJWKClient (key rotation).
            signing_key = self.jwk_client.get_signing_key_from_jwt(token)
        except jwt.PyJWKClientConnectionError as exc:
            raise AuthProviderError(f"Cannot fetch JWKS: {exc}") from exc
        except jwt.PyJWTError as exc:
            raise AuthError("Token signing key not found.") from exc

        try:
            return jwt.decode(
                token,
                signing_key.key,
                algorithms=self.algorithms,
                audience=self.audiences,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Token has expired.") from exc
        except jwt.InvalidAudienceError as exc:
            raise AuthError("Token audience is not accepted.") from exc
        except jwt.InvalidIssuerError as exc:
            raise AuthError("Token issuer is not accepted.") from exc
        except jwt.PyJWTError as exc:
            raise AuthError("Invalid token.") from exc


@lru_cache(maxsize=4)
def _build_validator(
    issuer: str,
    audiences: tuple[str, ...],
    jwks_url: str,
    algorithms: tuple[str, ...],
    jwks_cache_seconds: int,
    http_timeout_seconds: int,
    leeway_seconds: int,
) -> OIDCTokenValidator:
    return OIDCTokenValidator(
        issuer,
        list(audiences),
        jwks_url=jwks_url,
        algorithms=list(algorithms),
        jwks_cache_seconds=jwks_cache_seconds,
        http_timeout_seconds=http_timeout_seconds,
        leeway_seconds=leeway_seconds,
    )


def get_token_validator() -> OIDCTokenValidator:
    """Return the process-wide validator for the current settings (JWKS cache is shared)."""
    return _build_validator(
        settings.OIDC_ISSUER_URL,
        tuple(settings.OIDC_AUDIENCE),
        settings.OIDC_JWKS_URL,
        tuple(settings.OIDC_ALGORITHMS),
        settings.OIDC_JWKS_CACHE_SECONDS,
        settings.OIDC_HTTP_TIMEOUT_SECONDS,
        settings.OIDC_LEEWAY_SECONDS,
    )


def clear_token_validator_cache() -> None:
    """Drop cached validators and their JWKS (tests, or after changing OIDC settings)."""
    _build_validator.cache_clear()


def _claim_at(claims: dict[str, Any], path: str) -> Any:
    """Read a dotted claim path such as `realm_access.roles`."""
    value: Any = claims
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return []


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _extract_roles(claims: dict[str, Any]) -> list[str]:
    if settings.OIDC_ROLES_CLAIM:
        return _unique(_as_str_list(_claim_at(claims, settings.OIDC_ROLES_CLAIM)))
    roles = _as_str_list(claims.get("roles"))
    roles += _as_str_list(_claim_at(claims, "realm_access.roles"))
    if settings.OIDC_CLIENT_ID:
        client_access = _claim_at(claims, "resource_access")
        if isinstance(client_access, dict):
            client_roles = client_access.get(settings.OIDC_CLIENT_ID)
            if isinstance(client_roles, dict):
                roles += _as_str_list(client_roles.get("roles"))
    return _unique(roles)


def _tenant_values(value: Any) -> list[str]:
    """Normalize a tenant claim: a string, a list of strings, or a Keycloak organization map
    (`{"<alias>": {...}}`, one key per organization)."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return _unique([item for entry in value for item in _tenant_values(entry)])
    if isinstance(value, dict):
        return _unique([str(key) for key in value if str(key)])
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)]
    return []


def _extract_tenants(claims: dict[str, Any]) -> list[str]:
    if settings.OIDC_TENANT_CLAIM:
        return _tenant_values(_claim_at(claims, settings.OIDC_TENANT_CLAIM))
    for name in DEFAULT_TENANT_CLAIMS:
        tenants = _tenant_values(claims.get(name))
        if tenants:
            return tenants
    return []


def user_from_claims(claims: dict[str, Any]) -> CurrentUser:
    """Map validated token claims to a CurrentUser (Keycloak and Entra ID claim names)."""
    email = claims.get("email") or claims.get("upn")
    preferred_username = claims.get("preferred_username")
    tenant_ids = _extract_tenants(claims)
    return CurrentUser(
        sub=str(claims["sub"]),
        email=str(email) if email else None,
        name=str(claims["name"]) if claims.get("name") else None,
        preferred_username=str(preferred_username) if preferred_username else None,
        roles=_extract_roles(claims),
        groups=_unique(_as_str_list(_claim_at(claims, settings.OIDC_GROUPS_CLAIM))),
        tenant_id=tenant_ids[0] if len(tenant_ids) == 1 else None,
        tenant_ids=tenant_ids,
        issuer=str(claims["iss"]) if claims.get("iss") else None,
        claims=claims,
    )


def user_from_local_claims(claims: dict[str, Any]) -> CurrentUser:
    """Map validated claims of a backend-issued (local account) token to a CurrentUser.

    `sub` is the `users.id`; `tenant_ids` are the application tenant ids of the `tenants` claim
    (memberships at issuance, re-checked per request); no IdP roles or groups.
    """
    tenant_ids = _tenant_values(claims.get("tenants"))
    email = claims.get("email")
    return CurrentUser(
        sub=str(claims["sub"]),
        email=str(email) if email else None,
        name=str(claims["name"]) if claims.get("name") else None,
        preferred_username=str(email) if email else None,
        tenant_id=tenant_ids[0] if len(tenant_ids) == 1 else None,
        tenant_ids=tenant_ids,
        issuer=str(claims["iss"]),
        auth_method="local",
        claims=claims,
    )


def dev_user() -> CurrentUser:
    """Fixed identity used when authentication is disabled (tenant: AUTH_DEV_TENANT)."""
    return CurrentUser(
        sub=settings.AUTH_DEV_USER_SUB,
        email=settings.AUTH_DEV_USER_EMAIL,
        name=settings.AUTH_DEV_USER_NAME,
        preferred_username=settings.AUTH_DEV_USER_SUB,
        roles=list(settings.AUTH_DEV_ROLES),
        issuer=DEV_ISSUER,
        auth_method="dev",
    )
