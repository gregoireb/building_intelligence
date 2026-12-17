"""Chat query and history API routes."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from backend.api.authorization import ProjectAccess, project_resource, require_project_permission
from backend.api.dependencies import RequestConnection, chat_rate_limit
from backend.api.modules import EnabledModules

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
from backend.db.audit import record_event
from backend.core.provenance import build_ai_provenance, build_export_metadata, legacy_ai_provenance
from backend.db.database import (
    Connection,
    create_chat_message,
    get_db_connection,
    iso_timestamp,
    json_value,
    list_chat_messages,
)
from backend.db.tenancy import TenantContext, tenant_tx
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


def _run_chat_graph_with_dedicated_connection(
    tenant: TenantContext,
    project_id: int,
    question: str,
    permissions: frozenset[str] | None = None,
    modules: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run the chat graph with a thread-local DB connection (tools open their own tenant_tx)."""
    conn = get_db_connection()
    try:
        return run_chat_graph(
            conn=conn,
            project_id=project_id,
            question=question,
            tenant=tenant,
            permissions=permissions,
            modules=modules,
        )
    finally:
        conn.close()


ChatScope = Literal["own", "all"]
ChatRead = Annotated[ProjectAccess, Depends(require_project_permission("chat.read_own", "chat.read_all"))]
ScopeQuery = Annotated[
    ChatScope | None,
    Query(
        description="`own`: the caller's thread (default when allowed). `all`: every thread of the "
        "project, legacy messages without an author included (needs chat.read_all; default for auditors)."
    ),
]


def _thread_owner(conn: Connection, access: ProjectAccess, scope: ChatScope | None) -> Any:
    """User whose thread to read (None: all threads), after checking chat.read_all for `all`."""
    if scope is None:
        scope = "all" if not access.can("chat.read_own") and access.can("chat.read_all") else "own"
    if scope == "own":
        return access.user_id
    access.require(conn, "chat.read_all", resource=project_resource(access.project_id, "chat:all"))
    return None


@router.post("", response_model=ChatResponse, dependencies=[Depends(chat_rate_limit)])
async def ask_project_chat(
    payload: ChatRequest,
    conn: RequestConnection,
    access: Annotated[ProjectAccess, Depends(require_project_permission("chat.ask"))],
    modules: EnabledModules,
) -> ChatResponse:
    """Run RAG chat for one project and persist user/assistant messages in the caller's thread.

    Two short tenant transactions (question, answer) around the agent run: no transaction is
    open while the LLM works. The agent only gets the tools of the tenant's enabled modules that
    the caller's permissions allow.
    """
    tenant, project_id = access.tenant, access.project_id
    tool_permissions = access.permissions if settings.AUTH_ENFORCEMENT == "enforce" else None
    with tenant_tx(conn, tenant):
        create_chat_message(conn, project_id=project_id, role="user", content=payload.question, sources=[])
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(
                _run_chat_graph_with_dedicated_connection,
                tenant,
                project_id,
                payload.question,
                tool_permissions,
                modules,
            ),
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
    with tenant_tx(conn, tenant):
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


@router.get("", response_model=list[ChatMessage])
def get_chat_history(conn: RequestConnection, access: ChatRead, scope: ScopeQuery = None) -> list[ChatMessage]:
    """Return the caller's chat thread (or every thread with `scope=all`), oldest first."""
    owner = _thread_owner(conn, access, scope)
    with tenant_tx(conn, access.tenant):
        return _load_history(conn, access.project_id, owner)


@router.get("/export", response_model=ChatExport)
def export_chat_history(
    response: Response, conn: RequestConnection, access: ChatRead, scope: ScopeQuery = None
) -> ChatExport:
    """Download the conversation as JSON, marked as containing AI-generated content."""
    project_id = access.project_id
    owner = _thread_owner(conn, access, scope)
    with tenant_tx(conn, access.tenant):
        messages = _load_history(conn, project_id, owner)
        record_event(
            conn,
            "chat.export",
            project_resource(project_id, "chat:own" if owner else "chat:all"),
            details={"messages": len(messages)},
        )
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


def _load_history(conn: Connection, project_id: int, user_id: Any) -> list[ChatMessage]:
    """Read one user's thread (`user_id` None: every thread) as API models, oldest first."""
    history: list[ChatMessage] = []
    rows = list_chat_messages(conn, project_id) if user_id is None else list_chat_messages(conn, project_id, user_id)
    for row in rows:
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
                user_id=str(row["user_id"]) if row.get("user_id") else None,
            )
        )
    return history


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def clear_chat_history(
    conn: RequestConnection,
    access: Annotated[ProjectAccess, Depends(require_project_permission("chat.clear_own"))],
) -> None:
    """Delete the caller's own thread. Other users' history is never deleted through the API
    (retention is a policy job, ADR 0002)."""
    with tenant_tx(conn, access.tenant):
        deleted = conn.execute(
            "DELETE FROM chat_messages WHERE project_id = %s AND user_id = %s", (access.project_id, access.user_id)
        ).rowcount
        record_event(conn, "chat.clear_own", project_resource(access.project_id, "chat:own"), details={"messages": deleted})
