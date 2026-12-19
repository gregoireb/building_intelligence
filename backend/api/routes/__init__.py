"""Route modules. Feature routers are mounted through the module registry (`backend.modules`);
only the pre-login local-account router is mounted directly by `backend.main`."""

from backend.api.routes.auth import router as auth_router
from backend.api.routes.sessions import admin_router as admin_sessions_router
from backend.api.routes.sessions import router as sessions_router

__all__ = ["admin_sessions_router", "auth_router", "sessions_router"]
