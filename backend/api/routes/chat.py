"""Chat query and history API routes."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response, status

from backend.api.dependencies import chat_rate_limit

from backend.api.schemas import (
    AIProvenance,
    ChatExport,
    ChatExportMetadata,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    SourceChunk,
)
from backend.core.config import settings
from backend.core.provenance import build_ai_provenance, build_export_metadata, legacy_ai_provenance
from backend.db.database import (
    create_chat_message,
    get_db_connection,
    get_project,
    iso_timestamp,
    json_value,
    list_chat_messages,
)
from backend.rag.chain import run_chat_graph

router = APIRouter(prefix="/api/v1/projects/{project_id}/chat", tags=["chat"])


def _distance_to_similarity(distance: object) -> float | None:
    if not isinstance(distance, (int, float)):
        return None
    similarity = 1.0 - float(distance)
    return max(0.0, min(1.0, similarity))


def _public_route_name(route_name: object) -> str:
    normalized = str(route_name or "unknown")
    if normalized == "grounded_fallback":
        return "grounded_answer"
    return normalized


def _to_source_chunk(item: dict[str, Any]) -> SourceChunk:
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return SourceChunk(
        text=str(item.get("text") or ""),
        source_type=str(item.get("source_type") or item.get("type") or "unknown"),
        source_id=str(item.get("source_id") or item.get("id") or "unknown"),
        page=metadata.get("page") if isinstance(metadata.get("page"), int) else None,
        storey=metadata.get("storey") if isinstance(metadata.get("storey"), str) else None,
        score=_distance_to_similarity(item.get("distance")),
    )


def _run_chat_graph_with_dedicated_connection(project_id: int, question: str) -> dict[str, Any]:
    """Run the chat graph with a thread-local DB connection."""
    conn = get_db_connection()
    try:
        return run_chat_graph(conn=conn, project_id=project_id, question=question)
    finally:
        conn.close()


@router.post("", response_model=ChatResponse, dependencies=[Depends(chat_rate_limit)])
async def ask_project_chat(project_id: int, payload: ChatRequest) -> ChatResponse:
    """Run RAG chat for one project and persist user/assistant messages."""
    conn = get_db_connection()
    try:
        if get_project(conn, project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found.")

        create_chat_message(conn, project_id=project_id, role="user", content=payload.question, sources=[])
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_run_chat_graph_with_dedicated_connection, project_id, payload.question),
                timeout=settings.CHAT_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="The assistant took too long to answer. Please retry.",
            ) from exc
        answer = str(result.get("response") or "")
        raw_sources = result.get("sources", [])
        sources = [_to_source_chunk(item) for item in raw_sources if isinstance(item, dict)]
        generated_at = datetime.now(tz=timezone.utc)
        provenance = build_ai_provenance(generated_at)
        create_chat_message(
            conn,
            project_id=project_id,
            role="assistant",
            content=answer,
            sources=[source.model_dump() for source in sources],
            provenance=provenance,
        )
        return ChatResponse(
            answer=answer,
            sources=sources,
            route_used=_public_route_name(result.get("route")),
            created_at=generated_at,
            provenance=AIProvenance.model_validate(provenance),
        )
    finally:
        conn.close()


@router.get("", response_model=list[ChatMessage])
def get_chat_history(project_id: int) -> list[ChatMessage]:
    """Return full chat history for one project in chronological order."""
    conn = get_db_connection()
    try:
        if get_project(conn, project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        return _load_history(conn, project_id)
    finally:
        conn.close()


@router.get("/export", response_model=ChatExport)
def export_chat_history(project_id: int, response: Response) -> ChatExport:
    """Download the project conversation as JSON, marked as containing AI-generated content."""
    conn = get_db_connection()
    try:
        if get_project(conn, project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        messages = _load_history(conn, project_id)
    finally:
        conn.close()
    response.headers["Content-Disposition"] = f'attachment; filename="project-{project_id}-chat.json"'
    return ChatExport(
        export_metadata=ChatExportMetadata.model_validate(build_export_metadata()),
        project_id=project_id,
        messages=messages,
    )


def _row_provenance(row: dict[str, Any]) -> dict[str, Any] | None:
    """Return stored provenance; assistant rows predating provenance are still marked AI-generated."""
    provenance = json_value(row.get("provenance"), None)
    if isinstance(provenance, dict):
        return provenance
    if str(row.get("role")) == "assistant":
        return legacy_ai_provenance(row.get("created_at"))
    return None


def _load_history(conn: Any, project_id: int) -> list[ChatMessage]:
    """Read persisted chat messages for one project as API models, oldest first."""
    history: list[ChatMessage] = []
    for row in list_chat_messages(conn, project_id):
        sources = row.get("sources", [])
        if isinstance(sources, str):
            sources = json.loads(sources) if sources.strip() else []
        provenance = _row_provenance(row)
        history.append(
            ChatMessage(
                id=int(row["id"]),
                role=str(row["role"]),
                content=str(row["content"]),
                sources=sources,
                created_at=iso_timestamp(row["created_at"]),
                provenance=AIProvenance.model_validate(provenance) if provenance else None,
            )
        )
    return history


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def clear_chat_history(project_id: int) -> None:
    """Delete all persisted chat messages for one project."""
    conn = get_db_connection()
    try:
        if get_project(conn, project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        conn.execute("DELETE FROM chat_messages WHERE project_id = %s", (project_id,))
    finally:
        conn.close()
