"""Route module exports."""

from backend.api.routes.admin import router as admin_router
from backend.api.routes.auth import router as auth_router
from backend.api.routes.cadastre import router as cadastre_router
from backend.api.routes.carbon import router as carbon_router
from backend.api.routes.chat import router as chat_router
from backend.api.routes.files import router as files_router
from backend.api.routes.me import router as me_router
from backend.api.routes.members import router as members_router
from backend.api.routes.projects import router as projects_router
from backend.api.routes.sessions import admin_router as admin_sessions_router
from backend.api.routes.sessions import router as sessions_router

__all__ = [
    "admin_sessions_router",
    "admin_router",
    "auth_router",
    "cadastre_router",
    "carbon_router",
    "chat_router",
    "files_router",
    "me_router",
    "members_router",
    "projects_router",
    "sessions_router",
]
