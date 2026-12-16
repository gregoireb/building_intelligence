"""FastAPI application entrypoint for Building Intelligence backend."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.api.dependencies import get_current_user
from backend.api.routes import (
    cadastre_router,
    carbon_router,
    chat_router,
    files_router,
    me_router,
    projects_router,
)
from backend.core.config import settings
from backend.db.bootstrap import prepare_database
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Apply or verify DB migrations and check the runtime role at startup."""
    prepare_database()
    yield


app = FastAPI(title="Building Intelligence API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Every /api/v1 router requires an authenticated user; /health stays open.
API_V1_ROUTERS = (
    me_router,
    projects_router,
    files_router,
    chat_router,
    carbon_router,
    cadastre_router,
)
for api_router in API_V1_ROUTERS:
    app.include_router(api_router, dependencies=[Depends(get_current_user)])


@app.get("/health", tags=["health"])
def get_health() -> dict[str, str]:
    """Return basic service health status."""
    return {"status": "ok"}
