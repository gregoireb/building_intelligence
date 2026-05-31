"""FastAPI application entrypoint for Building Intelligence backend."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.api.routes import carbon_router, chat_router, files_router, projects_router
from backend.core.config import settings
from backend.db.database import init_db
from backend.rag.embedder import load_model

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize DB and warm embedding model once at startup."""
    init_db()
    try:
        load_model()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Embedding model warmup skipped due to startup error: %s", exc)
    yield


app = FastAPI(title="Building Intelligence API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(projects_router)
app.include_router(files_router)
app.include_router(chat_router)
app.include_router(carbon_router)


@app.get("/health", tags=["health"])
def get_health() -> dict[str, str]:
    """Return basic service health status."""
    return {"status": "ok"}
