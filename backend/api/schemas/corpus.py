"""Pydantic schemas for tenant-scoped licensed corpora (ticket #85)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

CORPUS_NAME_MAX_LENGTH = 200
CORPUS_DESCRIPTION_MAX_LENGTH = 2000
LICENCE_NAME_MAX_LENGTH = 200
LICENSOR_MAX_LENGTH = 200
LICENCE_NOTES_MAX_LENGTH = 4000


class CorpusCreate(BaseModel):
    """A new licensed corpus (norms, standards, label referentials) and its licence."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=CORPUS_NAME_MAX_LENGTH, description="Unique within the tenant, e.g. `Eurocodes`.")
    description: str | None = Field(default=None, max_length=CORPUS_DESCRIPTION_MAX_LENGTH)
    licence_name: str = Field(
        min_length=1, max_length=LICENCE_NAME_MAX_LENGTH, description="Licence or subscription, e.g. `AFNOR Sagaweb 2026`."
    )
    licensor: str | None = Field(default=None, max_length=LICENSOR_MAX_LENGTH, description="e.g. `AFNOR`, `DIN Media`.")
    licence_expires_at: datetime | None = Field(
        default=None, description="After this instant the corpus is no longer retrieved. Null: no expiry."
    )
    licence_notes: str | None = Field(default=None, max_length=LICENCE_NOTES_MAX_LENGTH)


class CorpusUpdate(BaseModel):
    """Partial update of a corpus (fields left out are unchanged; null clears optional fields)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=CORPUS_NAME_MAX_LENGTH)
    description: str | None = Field(default=None, max_length=CORPUS_DESCRIPTION_MAX_LENGTH)
    licence_name: str | None = Field(default=None, min_length=1, max_length=LICENCE_NAME_MAX_LENGTH)
    licensor: str | None = Field(default=None, max_length=LICENSOR_MAX_LENGTH)
    licence_expires_at: datetime | None = None
    licence_notes: str | None = Field(default=None, max_length=LICENCE_NOTES_MAX_LENGTH)


class CorpusResponse(BaseModel):
    """A corpus with its licence metadata and counts."""

    id: int
    name: str
    description: str | None = None
    licence_name: str
    licensor: str | None = None
    licence_expires_at: str | None = None
    licence_notes: str | None = Field(default=None, description="Only returned to corpus managers.")
    licence_active: bool = Field(description="False once the licence has expired: the corpus is not retrieved.")
    file_count: int = 0
    chunk_count: int = 0
    project_count: int = Field(default=0, description="Projects that enabled the corpus.")
    created_by: str | None = None
    created_at: str
    updated_at: str


class ProjectCorpusResponse(BaseModel):
    """A corpus as seen from one project: licence summary and whether it is enabled there."""

    id: int
    name: str
    description: str | None = None
    licence_name: str
    licensor: str | None = None
    licence_expires_at: str | None = None
    licence_active: bool
    enabled: bool = Field(description="The project's assistant retrieves from this corpus.")
    enabled_at: str | None = None


class CorpusFileResponse(BaseModel):
    """A document of a corpus and its ingestion state."""

    id: int
    corpus_id: int
    filename: str
    file_type: str
    status: str = Field(description="pending, processing, success, partial or failed.")
    chunk_count: int = 0
    error_msg: str | None = None
    sha256: str | None = None
    uploaded_by: str | None = None
    created_at: str
    processed_at: str | None = None


class CorpusCitation(BaseModel):
    """Where a cited chunk comes from when it belongs to a licensed corpus."""

    corpus_id: int
    corpus_name: str
    licence_name: str
    licensor: str | None = None
    licence_expires_at: str | None = None
    document: str | None = Field(default=None, description="File name of the corpus document.")
