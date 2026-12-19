"""WebAuthn / passkey ceremonies of local accounts (py_webauthn). No database access here.

- Relying party: LOCAL_AUTH_WEBAUTHN_RP_ID (default: the host of LOCAL_AUTH_LINK_BASE_URL) and
  the origins in LOCAL_AUTH_WEBAUTHN_ORIGINS (default: the origin of LOCAL_AUTH_LINK_BASE_URL).
- Registration is stateless on the server: the options' random challenge, the user id and an
  expiry are sealed (AES-256-GCM, MFA encryption key, user id as associated data) into a
  `registration_token` the client sends back with the attestation. Attestation is `none`
  (no vendor metadata): a passkey proves possession of its private key, not its make.
- Login: the challenge of the assertion is derived from the MFA challenge token
  (SHA-256 of a label and the token), already single-use, expiring and attempt-limited, so no
  extra server state is needed. `allowCredentials` lists the user's credentials (second factor
  after the password, not username-less sign-in).
- `amr`: a backed-up (synced) passkey counts as a software key (`swk`), a device-bound one as a
  hardware key (`hwk`), as RFC 8176 defines them.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from webauthn.registration.verify_registration_response import VerifiedRegistration

from backend.core import mfa
from backend.core.config import settings

LOGIN_LABEL = b"bi-webauthn-login\x00"
REGISTRATION_AAD = b"bi-webauthn-registration:"
KNOWN_TRANSPORTS = {item.value for item in AuthenticatorTransport}


class PasskeyError(Exception):
    """A ceremony was refused. `str()` is safe to return; details stay in `reason`."""

    def __init__(self, reason: str, message: str = "The passkey could not be verified.") -> None:
        super().__init__(message)
        self.reason = reason


def rp_id() -> str:
    configured = settings.LOCAL_AUTH_WEBAUTHN_RP_ID.strip()
    return configured or (urlsplit(settings.LOCAL_AUTH_LINK_BASE_URL).hostname or "localhost")


def origins() -> list[str]:
    if settings.LOCAL_AUTH_WEBAUTHN_ORIGINS:
        return [origin.rstrip("/") for origin in settings.LOCAL_AUTH_WEBAUTHN_ORIGINS]
    parts = urlsplit(settings.LOCAL_AUTH_LINK_BASE_URL)
    return [f"{parts.scheme}://{parts.netloc}"]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError, TypeError) as exc:
        raise PasskeyError("malformed") from exc


def _timeout_ms() -> int:
    return settings.LOCAL_AUTH_WEBAUTHN_TIMEOUT_SECONDS * 1000


def _descriptors(credentials: list[dict[str, Any]]) -> list[PublicKeyCredentialDescriptor]:
    return [
        PublicKeyCredentialDescriptor(
            id=bytes(row["credential_id"]),
            transports=[AuthenticatorTransport(t) for t in row.get("transports") or [] if t in KNOWN_TRANSPORTS],
        )
        for row in credentials
    ]


def credential_id_of(credential: dict[str, Any]) -> bytes:
    raw = credential.get("rawId") or credential.get("id")
    if not isinstance(raw, str) or not raw:
        raise PasskeyError("malformed")
    return b64url_decode(raw)


# --------------------------------------------------------------------------- registration


def registration_options(
    user_id: uuid.UUID, email: str, display_name: str | None, existing: list[dict[str, Any]]
) -> tuple[dict[str, Any], str]:
    """(PublicKeyCredentialCreationOptions as JSON, registration token)."""
    challenge = os.urandom(32)
    options = generate_registration_options(
        rp_id=rp_id(),
        rp_name=settings.LOCAL_AUTH_MFA_ISSUER_NAME,
        user_name=email,
        user_id=user_id.bytes,
        user_display_name=display_name or email,
        challenge=challenge,
        timeout=_timeout_ms(),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=_descriptors(existing),
    )
    expires = int(time.time()) + settings.LOCAL_AUTH_WEBAUTHN_TIMEOUT_SECONDS
    sealed = mfa.seal(
        json.dumps({"c": _b64url(challenge), "exp": expires}).encode("ascii"),
        REGISTRATION_AAD + user_id.bytes,
    )
    return json.loads(options_to_json(options)), sealed


def verify_registration(user_id: uuid.UUID, registration_token: str, credential: dict[str, Any]) -> VerifiedRegistration:
    try:
        raw, _ = mfa.unseal(registration_token, REGISTRATION_AAD + user_id.bytes)
        state = json.loads(raw)
        challenge = b64url_decode(state["c"])
        expires = int(state["exp"])
    except (mfa.SecretDecryptionError, ValueError, KeyError, TypeError) as exc:
        raise PasskeyError("registration_token", "The passkey registration expired: start again.") from exc
    if expires < time.time():
        raise PasskeyError("registration_token", "The passkey registration expired: start again.")
    try:
        return verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id(),
            expected_origin=origins(),
        )
    except (InvalidRegistrationResponse, ValueError, KeyError, TypeError) as exc:
        raise PasskeyError("invalid_attestation") from exc


def transports_of(credential: dict[str, Any]) -> list[str]:
    response = credential.get("response")
    values = response.get("transports") if isinstance(response, dict) else None
    return [t for t in values if t in KNOWN_TRANSPORTS] if isinstance(values, list) else []


# --------------------------------------------------------------------------- authentication


def login_challenge(mfa_token: str) -> bytes:
    return hashlib.sha256(LOGIN_LABEL + mfa_token.encode("utf-8")).digest()


def authentication_options(mfa_token: str, credentials: list[dict[str, Any]]) -> dict[str, Any]:
    """PublicKeyCredentialRequestOptions (JSON) for the MFA challenge `mfa_token`."""
    options = generate_authentication_options(
        rp_id=rp_id(),
        challenge=login_challenge(mfa_token),
        timeout=_timeout_ms(),
        allow_credentials=_descriptors(credentials),
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    return json.loads(options_to_json(options))


def verify_assertion(
    mfa_token: str, credential: dict[str, Any], *, public_key: bytes, sign_count: int
) -> tuple[int, bool]:
    """(new signature counter, backed up) of a valid assertion; PasskeyError otherwise."""
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=login_challenge(mfa_token),
            expected_rp_id=rp_id(),
            expected_origin=origins(),
            credential_public_key=public_key,
            credential_current_sign_count=sign_count,
        )
    except (InvalidAuthenticationResponse, ValueError, KeyError, TypeError) as exc:
        raise PasskeyError("invalid_assertion") from exc
    return verified.new_sign_count, verified.credential_backed_up


def amr_for(backed_up: bool) -> list[str]:
    return ["pwd", "swk" if backed_up else "hwk", "mfa"]
