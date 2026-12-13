"""Route module exports."""

from backend.api.routes.cadastre import router as cadastre_router
from backend.api.routes.carbon import router as carbon_router
from backend.api.routes.chat import router as chat_router
from backend.api.routes.files import router as files_router
from backend.api.routes.me import router as me_router
from backend.api.routes.projects import router as projects_router

__all__ = [
    "cadastre_router",
    "carbon_router",
    "chat_router",
    "files_router",
    "me_router",
    "projects_router",
]
