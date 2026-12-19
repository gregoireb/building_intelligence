"""Schemas of the session endpoints (`/api/v1/auth/sessions`, `/api/v1/admin/users/{id}/sessions`)."""

from __future__ import annotations

from pydantic import BaseModel


class UserSession(BaseModel):
    """An open local-account session (refresh token family). No token material."""

    id: str
    created_at: str
    last_used_at: str
    expires_at: str
    # Client of the last sign-in or refresh: User-Agent (truncated) and IP network prefix
    # (/24 IPv4, /48 IPv6); the full address is never stored.
    user_agent: str | None = None
    ip_prefix: str | None = None
    # True for the session of the access token making the request (own sessions only).
    current: bool = False


class SessionRevoke(BaseModel):
    """Admin revocation: one session, or every session of the user when `session_id` is empty."""

    session_id: str | None = None


class RevokedSessions(BaseModel):
    revoked: int
