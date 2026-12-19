"""Local-account sessions: list and revoke your own; tenant admins list/revoke a member's.

A session is a refresh token family (one sign-in). Revoking it ends it at once: its refresh
token is refused and its access tokens fail the per-request session check
(`require_local_session`). See docs/authentication.md#sessions.

- `/api/v1/auth/sessions`: the caller's own sessions (local identity; bearer token, no cookie).
- `/api/v1/admin/users/{user_id}/sessions`: a tenant member's sessions (`tenant.manage_users`,
  audited in the tenant). Sessions belong to the user, not to a tenant: revoking them signs the
  user out everywhere, in every tenant.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from backend.api.authorization import AuthContext, require_local_identity, require_permission
from backend.api.dependencies import RequestConnection
from backend.api.pagination import PageRequest, page_params
from backend.api.schemas.sessions import RevokedSessions, SessionRevoke, UserSession
from backend.core import local_auth
from backend.core.auth import CurrentUser
from backend.core.config import settings
from backend.db import auth_sessions
from backend.db.audit import record_event
from backend.db.database import iso_timestamp
from backend.db.memberships import get_tenant_membership
from backend.db.tenancy import tenant_tx


def require_local_auth() -> None:
    if not settings.local_auth_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


router = APIRouter(
    prefix="/api/v1/auth/sessions", tags=["auth"], dependencies=[Depends(require_local_auth)]
)
admin_router = APIRouter(
    prefix="/api/v1/admin/users/{user_id}/sessions",
    tags=["admin"],
    dependencies=[Depends(require_local_auth)],
)

LocalUserDep = Annotated[CurrentUser, Depends(require_local_identity())]
ManageUsers = Annotated[AuthContext, Depends(require_permission("tenant.manage_users"))]

NOT_FOUND = "Session not found."


def _uuid(value: str, detail: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail) from exc


def _to_session(row: dict[str, Any], current: UUID | None = None) -> UserSession:
    return UserSession(
        id=str(row["id"]),
        created_at=iso_timestamp(row["created_at"]),
        last_used_at=iso_timestamp(row["last_used_at"]),
        expires_at=iso_timestamp(row["expires_at"]),
        user_agent=row.get("user_agent"),
        ip_prefix=row.get("ip_prefix"),
        current=current is not None and row["id"] == current,
    )


def _current_session(user: CurrentUser) -> UUID | None:
    try:
        return UUID(str(user.claims.get("sid", "")))
    except ValueError:
        return None


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --------------------------------------------------------------------------- own sessions


SessionsPage = Annotated[PageRequest, Depends(page_params("sessions", ("datetime", "uuid")))]


def _session_page(
    conn: RequestConnection, user_id: UUID, page: PageRequest, request: Request, response: Response
) -> list[dict[str, Any]]:
    rows = auth_sessions.list_sessions(conn, user_id, limit=page.fetch_limit, after=page.after)
    return page.finish(rows, lambda row: (row["created_at"], row["id"]), request, response)


@router.get("", response_model=list[UserSession])
def get_my_sessions(
    request: Request, response: Response, conn: RequestConnection, user: LocalUserDep, page: SessionsPage
) -> list[UserSession]:
    """The caller's open sessions, newest first (`current` marks this one; keyset-paginated)."""
    current = _current_session(user)
    return [_to_session(row, current) for row in _session_page(conn, UUID(user.sub), page, request, response)]


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_my_session(
    session_id: str, request: Request, conn: RequestConnection, user: LocalUserDep
) -> None:
    """End one of the caller's sessions (the current one too: it is then signed out)."""
    user_id = UUID(user.sub)
    target = _uuid(session_id, NOT_FOUND)
    if not auth_sessions.revoke_session(conn, user_id, target, reason="logout"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)
    local_auth.audit_for_user(
        conn,
        user_id,
        "auth.session_revoke",
        details={"session_id": str(target), "ip": _client_ip(request)},
    )


@router.post("/revoke-others", response_model=RevokedSessions)
def revoke_my_other_sessions(
    request: Request, conn: RequestConnection, user: LocalUserDep
) -> RevokedSessions:
    """End every session of the caller except the current one ("sign out everywhere else")."""
    user_id = UUID(user.sub)
    current = _current_session(user)
    revoked = auth_sessions.revoke_other_sessions(conn, user_id, current, reason="logout")
    local_auth.audit_for_user(
        conn,
        user_id,
        "auth.session_revoke",
        details={
            "scope": "others",
            "kept_session_id": str(current),
            "revoked": revoked,
            "ip": _client_ip(request),
        },
    )
    return RevokedSessions(revoked=revoked)


# --------------------------------------------------------------------------- tenant admins


def _member_id(conn: RequestConnection, auth: AuthContext, user_id: str) -> UUID:
    """A user of the admin's tenant (404 otherwise: users of other tenants are not revealed)."""
    member = _uuid(user_id, "User not found.")
    with tenant_tx(conn, auth.tenant, read_only=True):
        if get_tenant_membership(conn, member) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    return member


@admin_router.get("", response_model=list[UserSession])
def get_member_sessions(
    user_id: str,
    request: Request,
    response: Response,
    conn: RequestConnection,
    auth: ManageUsers,
    page: SessionsPage,
) -> list[UserSession]:
    """Open sessions of a tenant member, newest first (empty for OIDC-only users; keyset-paginated)."""
    member = _member_id(conn, auth, user_id)
    return [_to_session(row) for row in _session_page(conn, member, page, request, response)]


@admin_router.post("/revoke", response_model=RevokedSessions)
def revoke_member_sessions(
    user_id: str, conn: RequestConnection, auth: ManageUsers, payload: SessionRevoke | None = None
) -> RevokedSessions:
    """Revoke one session (`session_id`) or all sessions of a tenant member. Audited."""
    member = _member_id(conn, auth, user_id)
    target = _uuid(payload.session_id, NOT_FOUND) if payload and payload.session_id else None
    if target is not None:
        revoked = int(auth_sessions.revoke_session(conn, member, target, reason="admin"))
        if not revoked:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)
    else:
        revoked = auth_sessions.revoke_other_sessions(conn, member, None, reason="admin")
    with tenant_tx(conn, auth.tenant):
        record_event(
            conn,
            "tenant.manage_users",
            f"user:{member}",
            details={
                "change": "revoke_sessions",
                "session_id": str(target) if target else "all",
                "revoked": revoked,
            },
        )
    return RevokedSessions(revoked=revoked)
