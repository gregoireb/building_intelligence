"""Backend-issued access tokens for local accounts: signing keys, JWKS, issuance, validation.

Access tokens are short-lived JWTs (LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS, default 10 minutes):

    header  {"alg": "EdDSA" | "RS256", "typ": "at+jwt", "kid": <RFC 7638 thumbprint>}
    claims  iss = LOCAL_AUTH_ISSUER, aud = LOCAL_AUTH_AUDIENCE, sub = users.id, iat, nbf, exp,
            jti (random), sid (session = refresh token family id), email, name,
            tenants (ids of the active tenants where the user had an active membership when the
            token was issued: candidates only, membership is re-checked on every request),
            amr = ["pwd"], or ["pwd", "otp"] once the second factor was verified (MFA)

Keys: the signing key (LOCAL_AUTH_SIGNING_KEY_FILE or LOCAL_AUTH_SIGNING_KEY, Ed25519 or RSA)
plus previous keys still accepted (LOCAL_AUTH_VERIFICATION_KEY_FILES); all public keys are
published at `/.well-known/jwks.json`. The `kid` is derived from the key itself, so rotating is:
add the new key, move the old one to the verification list, remove it after one access-token
lifetime. Without a configured key, dev/test use an ephemeral one (startup refuses that in
staging/prod).

Opaque tokens (refresh, invitation, password reset) are 256-bit random strings; only their
SHA-256 is stored.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from backend.core.auth import AuthError
from backend.core.config import settings

logger = logging.getLogger(__name__)

ACCESS_TOKEN_TYPE = "at+jwt"
REQUIRED_CLAIMS = ("exp", "iat", "iss", "aud", "sub", "jti", "sid")
MIN_RSA_BITS = 2048


class LocalKeyError(RuntimeError):
    """The configured signing or verification key cannot be used."""


@dataclass(frozen=True)
class LocalKey:
    """One key of the local issuer (private part only for the signing key)."""

    kid: str
    alg: str
    public_key: Any
    private_key: Any = None
    public_jwk: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LocalKeyRing:
    signing: LocalKey
    keys: dict[str, LocalKey]  # by kid, signing key included
    ephemeral: bool = False

    @property
    def algorithms(self) -> list[str]:
        return sorted({key.alg for key in self.keys.values()})

    def jwks(self) -> dict[str, list[dict[str, str]]]:
        return {"keys": [key.public_jwk for key in self.keys.values()]}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _public_jwk(public_key: Any) -> tuple[str, dict[str, str]]:
    """(alg, JWK members) of a public key; RFC 7638 required members only."""
    if isinstance(public_key, ed25519.Ed25519PublicKey):
        raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return "EdDSA", {"crv": "Ed25519", "kty": "OKP", "x": _b64url(raw)}
    if isinstance(public_key, rsa.RSAPublicKey):
        if public_key.key_size < MIN_RSA_BITS:
            raise LocalKeyError(f"RSA keys must have at least {MIN_RSA_BITS} bits.")
        numbers = public_key.public_numbers()

        def _int(value: int) -> str:
            return _b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))

        return "RS256", {"e": _int(numbers.e), "kty": "RSA", "n": _int(numbers.n)}
    raise LocalKeyError("Only Ed25519 and RSA keys are supported for local tokens.")


def make_local_key(private_or_public_key: Any) -> LocalKey:
    """Wrap a key; the kid is its RFC 7638 JWK thumbprint (SHA-256)."""
    is_private = isinstance(private_or_public_key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey))
    public_key = private_or_public_key.public_key() if is_private else private_or_public_key
    alg, members = _public_jwk(public_key)
    canonical = json.dumps(members, sort_keys=True, separators=(",", ":")).encode("utf-8")
    kid = _b64url(hashlib.sha256(canonical).digest())
    jwk = {**members, "kid": kid, "alg": alg, "use": "sig"}
    return LocalKey(kid=kid, alg=alg, public_key=public_key, private_key=private_or_public_key if is_private else None, public_jwk=jwk)


def _load_pem(data: bytes, *, source: str, private: bool) -> Any:
    try:
        if private:
            return serialization.load_pem_private_key(data, password=None)
        try:
            return serialization.load_pem_private_key(data, password=None)
        except (ValueError, TypeError):
            return serialization.load_pem_public_key(data)
    except (ValueError, TypeError) as exc:
        raise LocalKeyError(f"Cannot read the PEM key from {source} (unencrypted PEM expected).") from exc


def build_keyring() -> LocalKeyRing:
    """Load the keys from settings (or create an ephemeral one in dev/test)."""
    ephemeral = False
    if settings.LOCAL_AUTH_SIGNING_KEY_FILE:
        path = Path(settings.LOCAL_AUTH_SIGNING_KEY_FILE)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise LocalKeyError(f"Cannot read LOCAL_AUTH_SIGNING_KEY_FILE ({exc.strerror}).") from exc
        signing_key = _load_pem(data, source="LOCAL_AUTH_SIGNING_KEY_FILE", private=True)
    elif settings.LOCAL_AUTH_SIGNING_KEY.strip():
        signing_key = _load_pem(
            settings.LOCAL_AUTH_SIGNING_KEY.strip().encode("utf-8"), source="LOCAL_AUTH_SIGNING_KEY", private=True
        )
    else:
        if settings.is_strict_environment:
            raise LocalKeyError("LOCAL_AUTH_SIGNING_KEY_FILE (or LOCAL_AUTH_SIGNING_KEY) is required.")
        logger.warning(
            "No LOCAL_AUTH_SIGNING_KEY_FILE: using an ephemeral signing key (local sessions end at restart "
            "and differ per worker)."
        )
        signing_key = ed25519.Ed25519PrivateKey.generate()
        ephemeral = True
    signing = make_local_key(signing_key)
    keys = {signing.kid: signing}
    for name in settings.LOCAL_AUTH_VERIFICATION_KEY_FILES:
        try:
            data = Path(name).read_bytes()
        except OSError as exc:
            raise LocalKeyError(f"Cannot read a LOCAL_AUTH_VERIFICATION_KEY_FILES entry ({exc.strerror}).") from exc
        key = make_local_key(_load_pem(data, source="LOCAL_AUTH_VERIFICATION_KEY_FILES", private=False))
        keys.setdefault(key.kid, LocalKey(key.kid, key.alg, key.public_key, None, key.public_jwk))
    return LocalKeyRing(signing=signing, keys=keys, ephemeral=ephemeral)


_keyring: LocalKeyRing | None = None
_keyring_lock = threading.Lock()


def get_keyring() -> LocalKeyRing:
    """The process-wide key ring (loaded once; `reset_keyring` after changing key settings)."""
    global _keyring
    with _keyring_lock:
        if _keyring is None:
            _keyring = build_keyring()
        return _keyring


def reset_keyring(keyring: LocalKeyRing | None = None) -> None:
    """Drop the cached key ring, or install `keyring` (tests)."""
    global _keyring
    with _keyring_lock:
        _keyring = keyring


# --------------------------------------------------------------------------- access tokens


@dataclass(frozen=True)
class IssuedAccessToken:
    token: str
    expires_in: int
    jti: str


def issue_access_token(
    *,
    user_id: uuid.UUID | str,
    session_id: uuid.UUID | str,
    tenant_ids: list[str],
    email: str | None = None,
    name: str | None = None,
    amr: list[str] | None = None,
    now: int | None = None,
) -> IssuedAccessToken:
    """Sign an access token for a local user (see the module docstring for the claims)."""
    keyring = get_keyring()
    issued_at = int(now if now is not None else time.time())
    ttl = int(settings.LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS)
    jti = uuid.uuid4().hex
    claims: dict[str, Any] = {
        "iss": settings.LOCAL_AUTH_ISSUER,
        "aud": settings.LOCAL_AUTH_AUDIENCE,
        "sub": str(user_id),
        "iat": issued_at,
        "nbf": issued_at,
        "exp": issued_at + ttl,
        "jti": jti,
        "sid": str(session_id),
        "tenants": [str(t) for t in tenant_ids],
        "amr": list(amr or ["pwd"]),
    }
    if email:
        claims["email"] = email
    if name:
        claims["name"] = name
    token = jwt.encode(
        claims,
        keyring.signing.private_key,
        algorithm=keyring.signing.alg,
        headers={"kid": keyring.signing.kid, "typ": ACCESS_TOKEN_TYPE},
    )
    return IssuedAccessToken(token=token, expires_in=ttl, jti=jti)


class LocalTokenValidator:
    """Validate access tokens of the local issuer: exact iss/aud, alg allow-list, known kid."""

    def validate(self, token: str) -> dict[str, Any]:
        keyring = get_keyring()
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("Malformed token.") from exc
        if header.get("typ") != ACCESS_TOKEN_TYPE:
            raise AuthError("Token type is not accepted.")
        key = keyring.keys.get(str(header.get("kid") or ""))
        if key is None:
            raise AuthError("Token signing key not found.")
        if header.get("alg") != key.alg:
            raise AuthError("Token signing algorithm is not allowed.")
        try:
            claims = jwt.decode(
                token,
                key.public_key,
                algorithms=[key.alg],
                audience=settings.LOCAL_AUTH_AUDIENCE,
                issuer=settings.LOCAL_AUTH_ISSUER,
                leeway=settings.OIDC_LEEWAY_SECONDS,
                options={"require": list(REQUIRED_CLAIMS)},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Token has expired.") from exc
        except jwt.InvalidAudienceError as exc:
            raise AuthError("Token audience is not accepted.") from exc
        except jwt.InvalidIssuerError as exc:
            raise AuthError("Token issuer is not accepted.") from exc
        except jwt.PyJWTError as exc:
            raise AuthError("Invalid token.") from exc
        try:
            uuid.UUID(str(claims["sub"]))
            uuid.UUID(str(claims["sid"]))
        except ValueError as exc:
            raise AuthError("Invalid token.") from exc
        return claims


# --------------------------------------------------------------------------- opaque tokens


def new_opaque_token() -> str:
    """A 256-bit random token, URL-safe (no '.')."""
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> bytes:
    """SHA-256 of an opaque token: what the database stores (tokens are high-entropy)."""
    return hashlib.sha256(token.encode("utf-8")).digest()
