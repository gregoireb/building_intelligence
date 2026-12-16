"""Shared FastAPI dependencies."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.core.auth import (
    AuthError,
    AuthProviderError,
    CurrentUser,
    dev_user,
    get_token_validator,
    user_from_claims,
)
from backend.core.config import settings
from backend.core.rate_limit import get_limiter

logger = logging.getLogger(__name__)

# auto_error=False so a missing header yields our 401 (FastAPI's default is 403).
_bearer_scheme = HTTPBearer(auto_error=False, description="OIDC access token")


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
        return dev_user()
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        claims = get_token_validator().validate(credentials.credentials)
    except AuthError as exc:
        raise _unauthorized(str(exc)) from exc
    except AuthProviderError as exc:
        logger.error("OIDC provider unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity provider unavailable.",
        ) from exc
    return user_from_claims(claims)


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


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
