"""Pydantic schemas for project create/read API contracts."""

from __future__ import annotations

from pydantic import BaseModel, Field

# Input bounds: keep rows, logs and LLM prompts (project context) reasonably sized.
PROJECT_NAME_MAX_LENGTH = 200
PROJECT_DESCRIPTION_MAX_LENGTH = 5000
PROJECT_ADDRESS_MAX_LENGTH = 500


class ProjectCreate(BaseModel):
    """Payload used by clients to create a new project."""

    name: str = Field(min_length=1, max_length=PROJECT_NAME_MAX_LENGTH)
    description: str | None = Field(default=None, max_length=PROJECT_DESCRIPTION_MAX_LENGTH)
    address: str | None = Field(
        default=None,
        max_length=PROJECT_ADDRESS_MAX_LENGTH,
        description="Building address used for contextual enrichment (e.g., Geoportail lookup).",
    )


class ProjectUpdate(BaseModel):
    """Partial update of a project (fields left out are unchanged)."""

    name: str | None = Field(default=None, min_length=1, max_length=PROJECT_NAME_MAX_LENGTH)
    description: str | None = Field(default=None, max_length=PROJECT_DESCRIPTION_MAX_LENGTH)
    address: str | None = Field(default=None, max_length=PROJECT_ADDRESS_MAX_LENGTH)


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
