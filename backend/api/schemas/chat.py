"""Pydantic schemas for chat request/response and persisted messages."""

from __future__ import annotations

import json
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.core.config import settings


class ChatRequest(BaseModel):
    """Incoming user question payload for project chat endpoints."""

    question: str = Field(min_length=1, max_length=settings.CHAT_QUESTION_MAX_CHARS)


class SourceChunk(BaseModel):
    """Compact source reference used to cite retrieved evidence in answers."""

    text: str
    source_type: str
    source_id: str
    page: int | None = Field(default=None, description="PDF page number when available.")
    storey: str | None = Field(default=None, description="IFC building storey name when available.")
    score: float | None = Field(
        default=None,
        description="Optional retrieval similarity score normalized to [0, 1].",
    )


class GeneratedBy(BaseModel):
    """AI model that produced a piece of content."""

    provider: str = Field(description="LLM provider, e.g. `mistral` or `anthropic`.")
    model: str = Field(description="LLM model identifier, e.g. `mistral-large-latest`.")


class AIProvenance(BaseModel):
    """Machine-readable marker of AI-generated content (EU AI Act Art. 50(2))."""

    ai_generated: bool = Field(default=True, description="Always true for assistant answers.")
    generated_by: GeneratedBy | None = Field(
        default=None,
        description="Provider and model that generated the content (null for legacy messages).",
    )
    generated_at: str | None = Field(default=None, description="ISO-8601 generation timestamp.")
    system: str = Field(description="Name of the AI system that produced the content.")
    system_version: str | None = Field(default=None, description="Version of the AI system.")


class ChatResponse(BaseModel):
    """Answer returned by the chat system with route and source citations."""

    model_config = ConfigDict(
        json_encoders={datetime: lambda value: value.isoformat()},
    )

    answer: str
    sources: list[SourceChunk]
    route_used: str = Field(description="Tool/route selected by the chat orchestration layer.")
    created_at: datetime
    provenance: AIProvenance = Field(description="AI-generation metadata of the answer.")


class ChatMessage(BaseModel):
    """Stored chat history message returned by conversation history endpoints."""

    model_config = ConfigDict(
        json_encoders={datetime: lambda value: value.isoformat()},
    )

    id: int
    role: str
    content: str
    sources: list[SourceChunk]
    created_at: datetime
    provenance: AIProvenance | None = Field(
        default=None,
        description="AI-generation metadata; set on assistant messages, null for user messages.",
    )
    user_id: str | None = Field(
        default=None,
        description="Owner of the thread the message belongs to (null for messages stored before per-user threads).",
    )

    @field_validator("sources", mode="before")
    @classmethod
    def _parse_sources_json(cls, value: object) -> object:
        """Accept DB JSON string payloads and normalize them to list objects."""
        if isinstance(value, str):
            candidate = value.strip()
            if not candidate:
                return []
            loaded = json.loads(candidate)
            if not isinstance(loaded, list):
                msg = "sources JSON value must be a list."
                raise ValueError(msg)
            return loaded
        return value


class ChatExportMetadata(BaseModel):
    """Top-level marker of an export that contains AI-generated content."""

    contains_ai_generated_content: bool = True
    disclosure: str
    exported_at: str
    system: str
    system_version: str


class ChatExport(BaseModel):
    """Downloadable JSON export of a project conversation."""

    export_metadata: ChatExportMetadata
    project_id: int
    messages: list[ChatMessage]
