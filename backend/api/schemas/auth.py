"""Pydantic schemas of the local-account endpoints (`/api/v1/auth`, `/api/v1/admin/invitations`)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from backend.api.schemas.access import TenantRoleName, TenantSummary

# Deliberately loose (one @, a dot in the domain, no spaces): delivery proves the address.
_EMAIL_MAX = 254


def check_email(value: str) -> str:
    address = value.strip().lower()
    local, at, domain = address.partition("@")
    if not at or not local or "." not in domain or any(c.isspace() for c in address) or len(address) > _EMAIL_MAX:
        raise ValueError("Enter a valid email address.")
    return address


class AuthConfig(BaseModel):
    """Which sign-in methods the API accepts (public; lets the SPA show the right login)."""

    auth_enabled: bool
    oidc_enabled: bool
    local_auth_enabled: bool
    refresh_token_delivery: list[Literal["cookie", "body"]]
    mfa_methods: list[Literal["totp", "recovery_code", "webauthn"]] = Field(
        default_factory=list, description="Second factors local accounts can use (empty when local accounts are off)."
    )


class LoginRequest(BaseModel):
    email: str = Field(max_length=_EMAIL_MAX)
    password: str = Field(min_length=1, max_length=1024)
    token_delivery: Literal["cookie", "body"] = Field(
        default="cookie",
        description="`body` returns the refresh token in the response (non-browser clients; needs "
        "LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN=true).",
    )


class LocalUser(BaseModel):
    id: str
    email: str
    display_name: str | None = None


class TokenResponse(BaseModel):
    """A signed-in session. The refresh token is in the HttpOnly cookie unless body delivery."""

    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int = Field(description="Access-token lifetime in seconds.")
    refresh_expires_in: int = Field(description="Refresh-token lifetime in seconds (idle timeout).")
    refresh_token: str | None = Field(default=None, description="Only with token_delivery=body.")
    user: LocalUser
    tenants: list[TenantSummary] = Field(description="Tenants the user may select with X-Tenant.")
    amr: list[str] = Field(
        default_factory=lambda: ["pwd"],
        description="Authentication methods of the session: `pwd`, plus `mfa` (and `otp` for TOTP) after a second factor.",
    )
    mfa_enrollment_required: bool = Field(
        default=False,
        description="A tenant of the user requires MFA and this session has none: enrol first "
        "(tenant routes answer 403 `mfa_required` until then).",
    )


class MfaChallengeResponse(BaseModel):
    """Password accepted; send a TOTP or recovery code to `/login/mfa` with `mfa_token`, or a
    passkey assertion to `/login/webauthn` when `methods` has `webauthn`."""

    mfa_required: Literal[True] = True
    mfa_token: str = Field(description="Short-lived, single-use; not an access token.")
    expires_in: int
    methods: list[Literal["totp", "recovery_code", "webauthn"]]
    webauthn_options: dict[str, Any] | None = Field(
        default=None, description="PublicKeyCredentialRequestOptions (JSON, base64url) for navigator.credentials.get()."
    )


class MfaVerifyRequest(BaseModel):
    mfa_token: str = Field(min_length=1, max_length=512)
    code: str = Field(min_length=1, max_length=64, description="6-digit TOTP code or a recovery code.")
    token_delivery: Literal["cookie", "body"] = "cookie"


class MfaStatus(BaseModel):
    enabled: bool
    pending: bool = Field(description="An enrolment was started and not confirmed yet.")
    recovery_codes_remaining: int
    session_verified: bool = Field(description="This session passed a second factor.")
    required_by_tenants: list[str] = Field(description="Slugs of the user's tenants whose policy requires MFA.")
    passkeys: int = Field(default=0, description="Registered passkeys (WebAuthn), usable once MFA is enabled.")


class MfaEnrollRequest(BaseModel):
    password: str = Field(min_length=1, max_length=1024, description="Current password (re-authentication).")


class MfaEnrollResponse(BaseModel):
    """Shown once: the authenticator app reads `otpauth_uri` (QR code) or `secret` (manual entry)."""

    secret: str
    otpauth_uri: str


class MfaConfirmRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    token_delivery: Literal["cookie", "body"] = "cookie"


class MfaConfirmResponse(TokenResponse):
    """MFA is on: a new session (others ended) and the recovery codes, shown once."""

    recovery_codes: list[str]


class MfaDisableRequest(BaseModel):
    password: str = Field(min_length=1, max_length=1024)
    code: str = Field(default="", max_length=64, description="TOTP or recovery code (not needed for a pending enrolment).")
    token_delivery: Literal["cookie", "body"] = "cookie"


class MfaCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class RecoveryCodesResponse(BaseModel):
    recovery_codes: list[str]


class SecurityPolicy(BaseModel):
    """Tenant security policy (local accounts)."""

    mfa_required: bool
    updated_by: str | None = None
    updated_at: str | None = None


class SecurityPolicyUpdate(BaseModel):
    mfa_required: bool


class RefreshRequest(BaseModel):
    refresh_token: str | None = Field(
        default=None, max_length=512, description="Body delivery only; browsers send the cookie."
    )


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=1, max_length=1024)
    token_delivery: Literal["cookie", "body"] = "cookie"


class PasswordResetRequest(BaseModel):
    email: str = Field(max_length=_EMAIL_MAX)


class PasswordReset(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=1, max_length=1024)


class InvitationAccept(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    password: str = Field(min_length=1, max_length=1024)
    display_name: str | None = Field(default=None, max_length=200)
    token_delivery: Literal["cookie", "body"] = "cookie"


class InvitationCreate(BaseModel):
    email: str = Field(max_length=_EMAIL_MAX)
    tenant_role: TenantRoleName = "member"
    can_create_projects: bool = False

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return check_email(value)


class Invitation(BaseModel):
    """An invitation (never its token)."""

    id: str
    email: str
    tenant_role: TenantRoleName
    can_create_projects: bool
    status: Literal["pending", "accepted", "revoked", "expired"]
    invited_by: str | None = None
    created_at: str | None = None
    expires_at: str | None = None
    accepted_at: str | None = None
    accepted_by: str | None = None


# --------------------------------------------------------------------------- passkeys (WebAuthn)

# A PublicKeyCredential serialized as JSON (base64url fields), as navigator.credentials returns it.
CredentialJSON = dict[str, Any]


class PasskeyLoginRequest(BaseModel):
    mfa_token: str = Field(min_length=1, max_length=512)
    credential: CredentialJSON = Field(description="The assertion of navigator.credentials.get(), JSON-encoded.")
    token_delivery: Literal["cookie", "body"] = "cookie"


class PasskeyRegistrationStart(BaseModel):
    password: str = Field(min_length=1, max_length=1024, description="Current password (re-authentication).")


class PasskeyRegistrationOptions(BaseModel):
    options: dict[str, Any] = Field(description="PublicKeyCredentialCreationOptions (JSON, base64url).")
    registration_token: str = Field(description="Send back with the attestation; expires with the options.")


class PasskeyRegistrationFinish(BaseModel):
    registration_token: str = Field(min_length=1, max_length=2048)
    credential: CredentialJSON = Field(description="The attestation of navigator.credentials.create(), JSON-encoded.")
    name: str = Field(default="Passkey", max_length=100)


class Passkey(BaseModel):
    id: str
    name: str
    backed_up: bool = Field(description="Synced passkey (amr `swk`); false: device-bound (amr `hwk`).")
    transports: list[str]
    created_at: str
    last_used_at: str | None = None


class PasskeyDelete(BaseModel):
    password: str = Field(min_length=1, max_length=1024)
