"""Access-token verification across issuers: the external OIDC issuer and the local one.

The unverified `iss` claim only *selects* a validator from an exact allow-list
(OIDC_ISSUER_URL when OIDC is configured, LOCAL_AUTH_ISSUER when local accounts are on); that
validator then checks the signature with its own keys, its own algorithm allow-list, the exact
issuer, audience and expiry. Any other issuer is rejected before a key is looked up.
"""

from __future__ import annotations

import jwt

from backend.core.auth import AuthError, CurrentUser, get_token_validator, user_from_claims, user_from_local_claims
from backend.core.config import settings
from backend.core.local_tokens import LocalTokenValidator


def token_issuer(token: str) -> str:
    """The unverified `iss` of a JWT (routing only, never trusted by itself)."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError as exc:
        raise AuthError("Malformed token.") from exc
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer:
        raise AuthError("Token issuer is not accepted.")
    return issuer


def authenticate_token(token: str) -> CurrentUser:
    """Validate a bearer token from any accepted issuer and return the caller.

    Raises AuthError (401) or AuthProviderError (503, OIDC metadata unreachable).
    """
    issuer = token_issuer(token)
    if settings.local_auth_enabled and issuer == settings.LOCAL_AUTH_ISSUER:
        return user_from_local_claims(LocalTokenValidator().validate(token))
    if settings.oidc_enabled and issuer == settings.OIDC_ISSUER_URL:
        return user_from_claims(get_token_validator().validate(token))
    raise AuthError("Token issuer is not accepted.")
