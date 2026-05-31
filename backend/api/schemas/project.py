"""Pydantic schemas for project create/read API contracts."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ProjectCreate(BaseModel):
    """Payload used by clients to create a new project."""

    name: str
    description: str | None = None
    address: str | None = Field(
        default=None,
        description="Building address used for contextual enrichment (e.g., Geoportail lookup).",
    )


class ProjectResponse(BaseModel):
    """Project object returned by project listing/detail endpoints."""

    id: int
    name: str
    description: str | None = None
    address: str | None = None
    created_at: str
    file_count: int = Field(
        default=0,
        description="Number of files currently linked to the project.",
    )
