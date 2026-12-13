"""Current user endpoint."""

from __future__ import annotations

from fastapi import APIRouter

from backend.api.dependencies import CurrentUserDep
from backend.core.auth import CurrentUser

router = APIRouter(prefix="/api/v1", tags=["auth"])


@router.get("/me", response_model=CurrentUser)
def get_me(user: CurrentUserDep) -> CurrentUser:
    """Return the authenticated user (the fixed dev user when AUTH_ENABLED is false)."""
    return user
