"""Chat query and history API routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse

from backend.api.authorization import ProjectAccess, project_resource, require_project_permission
from backend.api.dependencies import RequestConnection, chat_rate_limit
from backend.api.modules import EnabledModules
from backend.api.pagination import PageRequest, page_params

from backend.api.schemas.corpus import CorpusCitation
from backend.api.schemas import (
    AIProvenance,
    AnswerSupport,
    ChatExport,
    ChatExportMetadata,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    SourceChunk,
)
from backend.core.config import settings
from backend.db.audit import record_event
from backend.core.provenance import (
    build_error_provenance,
    build_export_metadata,
    build_reply_provenance,
    legacy_ai_provenance,
)
from backend.core.provenance_bundle import bundle_chunk_ids, bundle_filename, bundle_zip, build_bundle
from backend.core.storage import get_file_path
from backend.db.database import (
    Connection,
    create_chat_message,
    get_chat_message,
    get_chunks_with_files,
    get_db_connection,
    get_project,
    get_question_for_answer,
    iso_timestamp,
    json_value,
    list_chat_messages,
)
from backend.db.corpora import get_corpus_chunks_with_files
from backend.db.tenancy import TenantContext, tenant_tx
from backend.rag.chain import run_chat_graph
from backend.rag.prompts import ERROR_REPLY, TIMEOUT_REPLY

logger = logging.getLogger(__name__)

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
    corpus = item.get("corpus")
    return SourceChunk(
        corpus=CorpusCitation.model_validate(corpus) if isinstance(corpus, dict) else None,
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
        _store_error_reply(conn, tenant, project_id, TIMEOUT_REPLY, "timeout")
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=TIMEOUT_REPLY) from exc
    except Exception:
        _store_error_reply(conn, tenant, project_id, ERROR_REPLY, "internal_error")
        raise
    answer = str(result.get("response") or "")
    raw_sources = result.get("sources", [])
    sources = [_to_source_chunk(item) for item in raw_sources if isinstance(item, dict)]
    generated_at = datetime.now(tz=timezone.utc)
    route_used = _public_route_name(result.get("route"))
    generation = result.get("generation") if isinstance(result.get("generation"), dict) else None
    provenance = build_reply_provenance(generation, route=route_used, generated_at=generated_at)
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
        route_used=route_used,
        created_at=generated_at,
        provenance=AIProvenance.model_validate(provenance),
        support=_support(provenance),
    )


def _support(provenance: dict[str, Any] | None) -> AnswerSupport | None:
    """Answer policy result stored in a provenance record (None before schema 3 and for errors)."""
    support = (provenance or {}).get("answer_support")
    return AnswerSupport.model_validate(support) if isinstance(support, dict) else None


def _store_error_reply(conn: Connection, tenant: TenantContext, project_id: int, content: str, reason: str) -> None:
    """Keep the thread consistent: store the error shown to the user, marked as not AI-generated."""
    try:
        with tenant_tx(conn, tenant):
            create_chat_message(
                conn,
                project_id=project_id,
                role="assistant",
                content=content,
                sources=[],
                provenance=build_error_provenance(reason),
            )
    except Exception:  # never mask the original failure
        logger.warning("Could not store the error reply of a failed chat request.", exc_info=True)


ChatPage = Annotated[PageRequest, Depends(page_params("chat", ("datetime", "int")))]


@router.get("", response_model=list[ChatMessage])
def get_chat_history(
    request: Request,
    response: Response,
    conn: RequestConnection,
    access: ChatRead,
    page: ChatPage,
    scope: ScopeQuery = None,
) -> list[ChatMessage]:
    """Return the caller's chat thread (or every thread with `scope=all`), oldest first.

    Keyset-paginated from the end: the first page holds the latest `limit` messages; the cursor
    in X-Next-Cursor loads the messages before them (still oldest first within a page).
    """
    owner = _thread_owner(conn, access, scope)
    with tenant_tx(conn, access.tenant):
        rows = _history_rows(conn, access.project_id, owner, limit=page.fetch_limit, before=page.after)
    newest_first = page.finish(rows[::-1], lambda row: (row["created_at"], row["id"]), request, response)
    return [_to_chat_message(row) for row in reversed(newest_first)]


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
    contains_ai = any(m.provenance is not None and m.provenance.ai_generated for m in messages)
    return ChatExport(
        export_metadata=ChatExportMetadata.model_validate(
            build_export_metadata(contains_ai_generated_content=contains_ai)
        ),
        project_id=project_id,
        messages=messages,
    )


BundleFormat = Literal["json", "zip"]


@router.get(
    "/{message_id}/provenance",
    responses={
        200: {
            "description": "Provenance bundle of one assistant answer (JSON, or zip with `format=zip`).",
            "content": {"application/json": {}, "application/zip": {}},
        }
    },
)
def export_answer_provenance(
    message_id: int,
    conn: RequestConnection,
    access: ChatRead,
    bundle_format: Annotated[BundleFormat, Query(alias="format")] = "json",
) -> Response:
    """Download the provenance bundle of one assistant answer (ticket #86).

    The bundle holds the question, the answer, its provenance record (model, prompts, retrieval
    parameters, tool calls) and every cited or retrieved source chunk with file name, page, chunk
    id and content hashes. Readable by whoever can read the answer's thread: `chat.read_own` for
    the caller's thread, `chat.read_all` for another user's (or a legacy) thread. Audited.
    """
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        answer = get_chat_message(conn, project_id, message_id)
    if answer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found.")
    owner = answer.get("user_id")
    if owner is None or str(owner) != str(access.user_id):
        # Outside any transaction: a denial is audited in its own tenant_tx.
        access.require(conn, "chat.read_all", resource=project_resource(project_id, "chat:all"))
    with tenant_tx(conn, access.tenant):
        if str(answer["role"]) != "assistant":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provenance bundles exist only for assistant answers.",
            )
        project = get_project(conn, project_id) or {"id": project_id, "name": None}
        question = get_question_for_answer(conn, answer)
        provenance = _row_provenance(answer)
        sources = [item for item in json_value(answer.get("sources"), []) if isinstance(item, dict)]
        chunk_ids = bundle_chunk_ids(sources, provenance)
        chunk_rows = get_chunks_with_files(conn, project_id, chunk_ids)
        found = {int(row["id"]) for row in chunk_rows}
        # Licensed-corpus chunks the answer cited or retrieved (same tenant, RLS).
        chunk_rows += get_corpus_chunks_with_files(conn, [i for i in chunk_ids if i not in found])
        bundle = build_bundle(
            project=project,
            answer=answer,
            question=question,
            provenance=provenance,
            sources=sources,
            chunk_rows=chunk_rows,
            resolve_file_hash=lambda row: _file_hash(access.tenant, row),
            exported_by=str(access.user_id) if access.user_id else None,
        )
        record_event(
            conn,
            "chat.provenance_export",
            project_resource(project_id, f"chat_message:{message_id}"),
            details={"format": bundle_format, "sources": len(bundle["sources"])},
        )
    if bundle_format == "zip":
        return Response(
            content=bundle_zip(bundle),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{bundle_filename(project_id, message_id, "zip")}"'},
        )
    return JSONResponse(
        content=json.loads(json.dumps(bundle, default=str)),
        headers={"Content-Disposition": f'attachment; filename="{bundle_filename(project_id, message_id, "json")}"'},
    )


def _file_hash(tenant: TenantContext, row: dict[str, Any]) -> tuple[str | None, str]:
    """SHA-256 of a chunk's source file: recorded at upload, else hashed now from storage."""
    if row.get("file_sha256"):
        return str(row["file_sha256"]), "recorded_at_upload"
    if not row.get("storage_key"):
        return None, "unavailable"
    try:
        path = get_file_path(tenant.tenant_id, str(row["storage_key"]))
    except (FileNotFoundError, ValueError, OSError):
        return None, "unavailable"
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest(), "computed_at_export"


def _row_provenance(row: dict[str, Any]) -> dict[str, Any] | None:
    """Return stored provenance; assistant rows predating provenance are still marked AI-generated."""
    provenance = json_value(row.get("provenance"), None)
    if isinstance(provenance, dict):
        return provenance
    if str(row.get("role")) == "assistant":
        return legacy_ai_provenance(row.get("created_at"))
    return None


def _to_chat_message(row: dict[str, Any]) -> ChatMessage:
    sources = row.get("sources", [])
    if isinstance(sources, str):
        sources = json.loads(sources) if sources.strip() else []
    provenance = _row_provenance(row)
    return ChatMessage(
        id=int(row["id"]),
        role=str(row["role"]),
        content=str(row["content"]),
        sources=sources,
        created_at=iso_timestamp(row["created_at"]),
        provenance=AIProvenance.model_validate(provenance) if provenance else None,
        support=_support(provenance),
        user_id=str(row["user_id"]) if row.get("user_id") else None,
    )


def _history_rows(
    conn: Connection, project_id: int, user_id: Any, *, limit: int | None = None, before: Any = None
) -> list[dict[str, Any]]:
    """One user's thread (`user_id` None: every thread), oldest first; see `list_chat_messages`."""
    if user_id is None:
        return list_chat_messages(conn, project_id, limit=limit, before=before)
    return list_chat_messages(conn, project_id, user_id, limit=limit, before=before)


def _load_history(conn: Connection, project_id: int, user_id: Any) -> list[ChatMessage]:
    """The whole thread (`user_id` None: every thread) as API models, oldest first (exports)."""
    return [_to_chat_message(row) for row in _history_rows(conn, project_id, user_id)]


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
