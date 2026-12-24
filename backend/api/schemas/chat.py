"""Pydantic schemas for chat request/response and persisted messages."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.schemas.corpus import CorpusCitation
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
    corpus: CorpusCitation | None = Field(
        default=None,
        description="Set when the chunk comes from a licensed corpus (`source_type` `corpus_chunk`): corpus name and licence.",
    )


class GeneratedBy(BaseModel):
    """AI model that produced a piece of content."""

    provider: str = Field(description="LLM provider, e.g. `mistral` or `anthropic`.")
    model: str = Field(description="Configured LLM model, e.g. `mistral-large-latest` (may be an alias).")
    model_version: str | None = Field(
        default=None,
        description="Exact model id the provider reported for the completion (null when not reported or legacy).",
    )


AnswerStatus = Literal["supported", "partially_supported", "unsupported"]


class AnswerSupport(BaseModel):
    """Answer policy result: how far the project sources support an answer (abstain-when-unsupported)."""

    policy_version: str = Field(description="Answer policy version, e.g. `answer-policy-v1`.")
    status: AnswerStatus = Field(
        description="`supported`: cites retrieved sources (or rests on structured tool data) and passes "
        "every check. `partially_supported`: evidence exists but a check failed. `unsupported`: the "
        "assistant abstained because no source supports an answer."
    )
    abstained: bool = Field(default=False, description="True when the reply is the fixed abstention text.")
    reason: str | None = Field(
        default=None,
        description="Abstention reason (`no_retrieved_chunks`, `low_relevance`, `empty_completion`) or "
        "first failed check (`no_citation`, `citations_present`, `citations_retrieved`, `numbers_in_sources`).",
    )
    source_count: int = Field(default=0, description="Cited chunks plus sources of structured tools that returned data.")
    cited_chunk_ids: list[int] = Field(default_factory=list, description="Chunks cited in the answer and retrieved in this turn.")
    checks: list[dict[str, Any]] = Field(
        default_factory=list, description="Deterministic checks performed (name, passed, details)."
    )
    llm_check: dict[str, Any] | None = Field(
        default=None,
        description="Advisory LLM support check (verdict, prompt version); null when disabled. Never changes `status`.",
    )


class AIProvenance(BaseModel):
    """Machine-readable marker of AI-generated content (EU AI Act Art. 50(2))."""

    schema_version: int = Field(default=1, description="Provenance record schema (1: before model/trace details).")
    ai_generated: bool = Field(
        default=True,
        description="True when a language model wrote the text; false for fixed system messages "
        "(no data found, refusal, error).",
    )
    reply_kind: Literal["llm_answer", "canned", "refusal", "error"] = Field(
        default="llm_answer",
        description="`llm_answer`: model text. `canned`: fixed text. `refusal`: the model refused. "
        "`error`: timeout or internal error.",
    )
    error: str | None = Field(default=None, description="Error reason for `error` replies (e.g. `timeout`).")
    generated_by: GeneratedBy | None = Field(
        default=None,
        description="Provider and model that generated the content (null for legacy and non-AI replies).",
    )
    generated_at: str | None = Field(default=None, description="ISO-8601 generation timestamp.")
    system: str = Field(description="Name of the AI system that produced the content.")
    system_version: str | None = Field(default=None, description="Version of the AI system.")
    llm: dict[str, Any] | None = Field(
        default=None,
        description="LLM calls made for the reply: provider, configured model, models reported, "
        "call count, finish reason, token usage, temperature.",
    )
    prompts: list[dict[str, Any]] = Field(
        default_factory=list, description="Prompt templates used (template, version, sha256)."
    )
    retrieval: dict[str, Any] | None = Field(
        default=None,
        description="Retrieval parameters and the chunks retrieved (id, sha256 of the text at answer time, distance).",
    )
    tool_calls: list[dict[str, Any]] = Field(default_factory=list, description="Agent tool calls (name, args).")
    answer_support: AnswerSupport | None = Field(
        default=None,
        description="Answer policy result (schema 3); null for refusals, errors and older records.",
    )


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
    support: AnswerSupport | None = Field(
        default=None,
        description="Support status of the answer (same as `provenance.answer_support`); null for refusals.",
    )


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
    support: AnswerSupport | None = Field(
        default=None,
        description="Support status of an assistant answer (from its provenance); null for user messages, "
        "refusals, errors and answers stored before the answer policy.",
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
