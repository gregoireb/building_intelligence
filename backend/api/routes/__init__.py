"""Route modules. Feature routers are mounted through the module registry (`backend.modules`);
only the pre-login local-account router is mounted directly by `backend.main`."""

from backend.api.routes.auth import router as auth_router

__all__ = ["auth_router"]
