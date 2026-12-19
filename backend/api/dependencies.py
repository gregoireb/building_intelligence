"""Shared FastAPI dependencies."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.core.auth import (
    AuthError,
    AuthProviderError,
    CurrentUser,
    dev_user,
)
from backend.core.config import settings
from backend.core.rate_limit import get_limiter
from backend.core.tokens import authenticate_token
from backend.core.tenant_resolution import (
    TenantAccessDeniedError,
    TenantSelectionRequiredError,
    resolve_tenant,
)
from backend.db.database import Connection, get_db_connection
from backend.db.local_accounts import session_active
from backend.db.tenancy import TenantContext, provision_user

logger = logging.getLogger(__name__)

# auto_error=False so a missing header yields our 401 (FastAPI's default is 403).
_bearer_scheme = HTTPBearer(auto_error=False, description="Access token (OIDC provider or local account)")


def _unauthorized(detail: str, error: str = "invalid_token") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": f'Bearer error="{error}"'},
    )


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> CurrentUser:
    """Authenticate the request from its bearer token.

    Declared sync on purpose: JWKS fetching is blocking, so FastAPI runs it in a thread pool.
    When AUTH_ENABLED is false, a fixed development user is returned.
    """
    if not settings.AUTH_ENABLED:
        if settings.is_strict_environment:  # refused at startup too; defence in depth
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Authentication is not configured.")
        return dev_user()
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return authenticate_token(credentials.credentials)
    except AuthError as exc:
        raise _unauthorized(str(exc)) from exc
    except AuthProviderError as exc:
        logger.error("OIDC provider unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity provider unavailable.",
        ) from exc


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


def get_request_connection() -> Iterator[Connection]:
    """One database connection per request (autocommit; units of work use `tenant_tx`)."""
    conn = get_db_connection()
    try:
        yield conn
    finally:
        conn.close()


RequestConnection = Annotated[Connection, Depends(get_request_connection)]


def get_tenant_context(
    user: CurrentUserDep,
    conn: RequestConnection,
    x_tenant: Annotated[
        str | None,
        Header(
            alias="X-Tenant",
            description="Tenant slug, to select among the tenants asserted by the token.",
        ),
    ] = None,
) -> TenantContext:
    """Resolve the request's tenant from the token and provision the user on first sight (JIT).

    403 when the token maps to no active tenant (or `X-Tenant` names one it does not assert),
    400 `tenant_selection_required` when it asserts several and no header selects one.
    """
    if user.auth_method == "local":
        require_local_session(conn, user)
    try:
        with conn.transaction():
            tenant = resolve_tenant(conn, user, x_tenant)
            if user.auth_method == "local":
                # The account exists (created with its credential); `sub` is the user id.
                user_id = UUID(user.sub)
            else:
                user_id = provision_user(
                    conn,
                    issuer=str(user.issuer),
                    subject=user.sub,
                    email=user.email,
                    display_name=user.name or user.preferred_username,
                )
    except TenantAccessDeniedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except TenantSelectionRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "tenant_selection_required",
                "message": str(exc),
                "tenants": exc.candidates,  # slugs (kept for older clients)
                "available_tenants": exc.tenants,  # [{slug, name}]
            },
        ) from exc
    # AUTH_ENFORCEMENT `log` / `off` (refused outside dev/test): denials are only logged, so the
    # project-membership RLS policies (migration 0015) must not hide what the API lets through.
    all_projects = None if settings.AUTH_ENFORCEMENT == "enforce" else f"auth_enforcement:{settings.AUTH_ENFORCEMENT}"
    return TenantContext(tenant_id=tenant["id"], slug=str(tenant["slug"]), user_id=user_id, all_projects=all_projects)


TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def require_local_session(conn: Connection, user: CurrentUser) -> None:
    """401 unless the session (`sid`) of a local access token is still open and its user active.

    Logout, refresh-token reuse, a password change or reset and disabling the user revoke the
    session: its access tokens stop working immediately instead of at expiry.
    """
    if not session_active(conn, user.claims.get("sid", ""), user.sub):
        raise _unauthorized("Session has ended.")


def _rate_limit_key(request: Request, user: CurrentUser) -> str:
    """Authenticated callers are limited per identity; anonymous (auth off) per client IP."""
    if settings.AUTH_ENABLED:
        return f"user:{user.sub}"
    client_host = request.client.host if request.client else "unknown"
    return f"ip:{client_host}"


def rate_limit(scope: str, per_minute_setting: str) -> Callable[[Request, CurrentUser], None]:
    """Build a dependency enforcing `settings.<per_minute_setting>` requests per minute.

    Runs after authentication (router dependency), so unauthenticated requests get 401, not 429.
    """

    def _enforce(request: Request, user: CurrentUserDep) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        per_minute = int(getattr(settings, per_minute_setting))
        if per_minute <= 0:
            return
        retry_after = get_limiter(scope, per_minute).acquire(_rate_limit_key(request, user))
        if retry_after > 0:
            logger.warning("Rate limit exceeded for scope %s.", scope)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please wait before retrying.",
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )

    return _enforce


chat_rate_limit = rate_limit("chat", "RATE_LIMIT_CHAT_PER_MINUTE")
upload_rate_limit = rate_limit("upload", "RATE_LIMIT_UPLOAD_PER_MINUTE")
