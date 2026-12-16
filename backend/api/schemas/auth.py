"""Pydantic schemas of the local-account endpoints (`/api/v1/auth`, `/api/v1/admin/invitations`)."""

from __future__ import annotations

from typing import Literal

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
