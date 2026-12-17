"""FastAPI application entrypoint for Building Intelligence backend."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI, HTTPException

from backend.api.dependencies import get_current_user
from backend.api.middleware import ScopedCORSMiddleware, SecurityMiddleware
from backend.api.routes import (
    admin_router,
    admin_sessions_router,
    auth_router,
    cadastre_router,
    carbon_router,
    chat_router,
    files_router,
    me_router,
    members_router,
    projects_router,
    sessions_router,
)
from backend.core.auth_housekeeping import run_periodic_purge
from backend.core.config import settings
from backend.core.local_tokens import get_keyring
from backend.db.bootstrap import prepare_database
from backend.core.log_config import configure_logging
from backend.core.startup_checks import enforce_security_baseline

configure_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Check the security baseline, then apply or verify DB migrations and the runtime role."""
    enforce_security_baseline(settings)
    if settings.local_auth_enabled:
        get_keyring()  # fail fast on an unreadable or unsupported signing key
    prepare_database()
    purge_task = None
    if settings.local_auth_enabled and settings.AUTH_PURGE_INTERVAL_SECONDS > 0:
        purge_task = asyncio.create_task(run_periodic_purge(settings.AUTH_PURGE_INTERVAL_SECONDS))
    try:
        yield
    finally:
        if purge_task is not None:
            purge_task.cancel()
            with suppress(asyncio.CancelledError):
                await purge_task


_docs_enabled = settings.api_docs_enabled
app = FastAPI(
    title="Building Intelligence API",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

# Order matters: the last middleware added is the outermost. CORS wraps the security middleware so
# its 413/500 responses still carry CORS headers and the browser can read them.
app.add_middleware(SecurityMiddleware, settings=settings)
app.add_middleware(ScopedCORSMiddleware, settings=settings)

# Every /api/v1 router requires an authenticated user; /health stays open. Each route also
# declares one RBAC requirement (backend/api/authorization.py; tests/integration/test_rbac_api.py
# fails on an unguarded route).
API_V1_ROUTERS = (
    me_router,
    projects_router,
    members_router,
    files_router,
    chat_router,
    carbon_router,
    cadastre_router,
    admin_router,
    admin_sessions_router,
)
for api_router in API_V1_ROUTERS:
    app.include_router(api_router, dependencies=[Depends(get_current_user)])
# Local accounts (/api/v1/auth): login and friends run before authentication; each route declares
# its own requirement (anonymous or local identity).
app.include_router(auth_router)
app.include_router(sessions_router)


@app.get("/health", tags=["health"])
def get_health() -> dict[str, str]:
    """Return basic service health status."""
    return {"status": "ok"}


@app.get("/.well-known/jwks.json", tags=["auth"])
def get_jwks() -> dict[str, list[dict[str, str]]]:
    """Public keys of the local token issuer (current and previous signing keys); 404 when off."""
    if not settings.local_auth_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    return get_keyring().jwks()
