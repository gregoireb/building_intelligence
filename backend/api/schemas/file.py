"""Pydantic schemas for file metadata and ingestion pipeline status."""

from __future__ import annotations

from pydantic import BaseModel, Field


class FileResponse(BaseModel):
    """File metadata returned by upload/list endpoints."""

    id: int
    project_id: int
    filename: str
    file_type: str
    status: str = Field(description="Current ingestion status (e.g., pending, processing, success, failed).")
    created_at: str
    uploaded_by: str | None = Field(
        default=None, description="User id of the uploader (null for files stored before RBAC)."
    )


class PipelineStatus(BaseModel):
    """Latest pipeline execution status for one file ingestion run."""

    file_id: int
    status: str
    chunk_count: int = Field(description="Number of valid chunks persisted for this run.")
    error_msg: str = Field(
        default="",
        description="Failure details when status is failed, empty string otherwise.",
    )
    run_at: str
