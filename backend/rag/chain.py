"""LangGraph ReAct tool-calling chain for project Q&A."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import create_react_agent
from pydantic import BaseModel, ConfigDict, Field

from backend.core.config import settings
from backend.db.database import Connection, json_value, search_similar_chunks
from backend.db.tenancy import TenantContext, tenant_tx
from backend.rag.embedder import embed_text
from backend.rag.llm import get_chat_model
from backend.rag.prompts import (
    AGENT_SYSTEM_PROMPT,
    EMPTY_COMPLETION_REPLY,
    GROUNDED_FALLBACK_SYSTEM_PROMPT,
    GROUNDED_FALLBACK_TEMPLATE,
    MODEL_REFUSAL_REPLY,
    NO_PROJECT_DATA_REPLY,
    agent_prompt_info,
    grounded_fallback_prompt_info,
)
from backend.rag.trace import ReplyKind, add_messages, add_retrieved_rows, is_refusal, new_trace

logger = logging.getLogger(__name__)


def run_chat_graph(
    conn: Connection,
    project_id: int,
    question: str,
    tenant: TenantContext,
    permissions: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run a tool-calling ReAct agent and return response, sources and a generation trace.

    `generation` describes how the reply was produced (reply kind, models reported by the
    provider, LLM calls, tool calls, prompt versions, retrieved chunk hashes); the API turns it
    into the answer's provenance record.

    `tenant` and `project_id` come from the authenticated request. No transaction is held while
    the model runs: each tool call opens its own short read-only `tenant_tx`. `permissions` are
    the caller's effective permissions on the project (ADR 0002): tools whose permission is
    missing are not offered to the model. None (system jobs, eval harness) offers every tool.
    """
    _validate_connection(conn)

    tools = _build_tools(conn, tenant, project_id, permissions)
    agent = create_react_agent(get_chat_model(), tools, prompt=AGENT_SYSTEM_PROMPT)
    # The project scope lives in the tool closures only; it is not exposed to the model.
    agent_input = {"messages": [{"role": "user", "content": question}]}
    result = agent.invoke(agent_input, {"recursion_limit": int(settings.AGENT_RECURSION_LIMIT)})

    messages = result.get("messages", [])
    trace = new_trace()
    trace["prompts"].append(agent_prompt_info())
    add_messages(trace, messages)
    final_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    if final_ai is not None and is_refusal(final_ai):
        return _with_generation(
            {"route": "refusal", "response": MODEL_REFUSAL_REPLY, "sources": []}, trace, "refusal"
        )
    response = ""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and _message_text(message).strip():
            response = _message_text(message).strip()
            break

    sources: list[dict[str, Any]] = []
    used_tools: list[str] = []
    for message in messages:
        if isinstance(message, ToolMessage):
            tool_name = message.name or "unknown_tool"
            used_tools.append(tool_name)
            try:
                tool_payload = json.loads(str(message.content))
                tool_sources = tool_payload.get("sources", [])
                if isinstance(tool_sources, list):
                    sources.extend(tool_sources)
            except json.JSONDecodeError:
                continue

    deduped_sources: list[dict[str, Any]] = []
    seen = set()
    for item in sources:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            deduped_sources.append(item)

    unique_tools = [name for name in dict.fromkeys(used_tools)]
    if not unique_tools:
        route = "vector_search"
    elif len(unique_tools) == 1:
        route = unique_tools[0]
    else:
        route = "multi_tool"

    output = {
        "route": route,
        "response": response,
        "sources": deduped_sources,
    }
    return _apply_grounded_response_guard(conn, tenant, project_id, question, output, trace)


def _with_generation(output: dict[str, Any], trace: dict[str, Any], reply_kind: ReplyKind) -> dict[str, Any]:
    """Attach the generation trace and how the reply text was produced."""
    return {**output, "generation": {**trace, "reply_kind": reply_kind}}


def _apply_grounded_response_guard(
    conn: Connection,
    tenant: TenantContext,
    project_id: int,
    question: str,
    output: dict[str, Any],
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Use a generic fallback when the initial answer is ungrounded or lacks sources."""
    trace = trace if trace is not None else new_trace()
    answer = str(output.get("response") or "").strip()
    sources = output.get("sources")
    has_sources = isinstance(sources, list) and len(sources) > 0
    if answer and has_sources and not _looks_hallucinated(answer):
        return _with_generation(output, trace, "llm_answer")
    return _build_grounded_fallback_answer(conn, tenant, project_id, question, trace)


def _looks_hallucinated(answer: str) -> bool:
    answer_lc = answer.lower()
    return any(
        marker in answer_lc
        for marker in (
            "api.example.com",
            "your_api_key",
            "hypothetical example",
            "google cloud",
            "document ai",
            "wikipedia",
            "i'm not able to access",
            "i need more information",
        )
    )


def _build_grounded_fallback_answer(
    conn: Connection,
    tenant: TenantContext,
    project_id: int,
    question: str,
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    trace = trace if trace is not None else new_trace()
    query_embedding = embed_text(question)
    with _read_only_tool_tx(conn, tenant):
        rows, _ = _search_project_chunks(conn, project_id, query_embedding, limit=int(settings.AGENT_RETRIEVAL_TOP_K))
        facts = _project_grounding_facts(conn, project_id)
    # The transaction is closed before the LLM call below.
    add_retrieved_rows(trace, rows)
    if not rows:
        # Fixed text: no language model wrote this reply.
        return _with_generation(
            {"route": "grounded_fallback", "response": NO_PROJECT_DATA_REPLY, "sources": []}, trace, "canned"
        )

    context_blocks: list[str] = []
    source_refs: list[dict[str, Any]] = []
    for row in rows:
        chunk_id = int(row["id"])
        source_refs.append({"type": "chunk", "id": chunk_id})
        text = str(row["text"]).strip()
        if text:
            context_blocks.append(f"[chunk {chunk_id}] {text}")

    prompt = GROUNDED_FALLBACK_TEMPLATE.format(
        question=question, facts=facts, context="\n\n".join(context_blocks)
    )
    trace["prompts"].append(grounded_fallback_prompt_info())
    completion = get_chat_model().invoke(
        [SystemMessage(content=GROUNDED_FALLBACK_SYSTEM_PROMPT), HumanMessage(content=prompt)]
    )
    if isinstance(completion, AIMessage):
        add_messages(trace, [completion])
        if is_refusal(completion):
            return _with_generation(
                {"route": "refusal", "response": MODEL_REFUSAL_REPLY, "sources": []}, trace, "refusal"
            )
    grounded_answer = _message_text(completion).strip()
    reply_kind: ReplyKind = "llm_answer"
    if not grounded_answer:
        grounded_answer = EMPTY_COMPLETION_REPLY
        reply_kind = "canned"

    deduped_sources: list[dict[str, Any]] = []
    seen = set()
    for item in source_refs:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            deduped_sources.append(item)

    return _with_generation(
        {"route": "grounded_fallback", "response": grounded_answer, "sources": deduped_sources},
        trace,
        reply_kind,
    )


def _project_grounding_facts(conn: Connection, project_id: int) -> str:
    """Build lightweight structured facts from project chunk metadata."""
    rows = conn.execute(
        """
        SELECT metadata
        FROM chunks
        WHERE project_id = %s AND source_type = 'ifc'
        """,
        (project_id,),
    ).fetchall()
    material_volume: dict[str, float] = {}
    total_volume = 0.0
    for row in rows:
        metadata = json_value(row["metadata"], {})
        if not isinstance(metadata, dict):
            continue
        volume = metadata.get("volume_m3")
        materials = metadata.get("materials")
        if not isinstance(volume, (int, float)):
            continue
        volume_value = float(volume)
        total_volume += volume_value
        if isinstance(materials, list) and materials:
            for raw in materials:
                label = str(raw).strip()
                if not label:
                    continue
                key = label.lower()
                material_volume[key] = material_volume.get(key, 0.0) + volume_value

    if not material_volume:
        return f"- total_ifc_volume_m3: {total_volume:.3f}\n- material_volume_m3: unavailable"

    lines = [f"- total_ifc_volume_m3: {total_volume:.3f}", "- material_volume_m3:"]
    for key, value in sorted(material_volume.items()):
        lines.append(f"  - {key}: {value:.3f}")
    return "\n".join(lines)


def _search_project_chunks(
    conn: Connection,
    project_id: int,
    query_embedding: list[float],
    limit: int = 8,
) -> tuple[list[dict[str, Any]], bool]:
    """Vector search inside the current tenant transaction, falling back to the latest chunks.

    Returns the rows and whether they carry distances. The search runs in a savepoint so a
    pgvector failure leaves the surrounding transaction usable for the fallback.
    """
    try:
        with conn.transaction():
            return search_similar_chunks(conn, project_id, query_embedding, limit=limit), True
    except psycopg.Error:
        logger.warning("Vector search failed; falling back to most recent chunks.", exc_info=True)
        rows = conn.execute(
            """
            SELECT id, text, metadata
            FROM chunks
            WHERE project_id = %s
            ORDER BY id DESC
            LIMIT %s
            """,
            (project_id, int(limit)),
        ).fetchall()
        return rows, False


def _message_text(message: Any) -> str:
    """Extract plain text from a chat model message (string or content blocks)."""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        ]
        return "".join(parts)
    return str(content)


def _validate_connection(conn: Connection) -> None:
    try:
        conn.execute("SELECT 1")
    except psycopg.Error as exc:
        raise RuntimeError("Database connection is closed or invalid.") from exc


# Only argument the model may pass to an agent tool. The project scope is deliberately absent: it
# is bound server-side when the tools are built for a request, so text in a prompt or in an uploaded
# document cannot redirect a tool to another project. Unknown arguments are rejected. (Comment, not
# docstring: a docstring would be sent to the model as the schema description.)
class ToolQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(description="The user's question or the information to look up.")


@contextmanager
def _read_only_tool_tx(conn: Connection, tenant: TenantContext) -> Iterator[None]:
    """Run tool queries in a read-only tenant transaction with a per-statement timeout."""
    with tenant_tx(
        conn,
        tenant,
        read_only=True,
        statement_timeout_ms=int(settings.AGENT_TOOL_STATEMENT_TIMEOUT_MS),
    ):
        yield


_SQL_METRICS_QUERY = """
    WITH m AS (
        SELECT source_type, metadata
        FROM chunks
        WHERE project_id = %(project_id)s
    )
    SELECT
        COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'floor_area_m2') = 'number'
                          THEN (metadata->>'floor_area_m2')::float8 END), 0)
      + COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'area_m2') = 'number'
                          THEN (metadata->>'area_m2')::float8 END), 0)
      + COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'surface_m2') = 'number'
                          THEN (metadata->>'surface_m2')::float8 END), 0) AS total_floor_area_m2,
        COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'volume_m3') = 'number'
                          THEN (metadata->>'volume_m3')::float8 END), 0) AS total_volume_m3,
        SUM(CASE WHEN source_type = 'api' AND jsonb_typeof(metadata->'surface_m2') = 'number'
                 THEN (metadata->>'surface_m2')::float8 END) AS geoportail_surface_m2,
        MIN(CASE WHEN jsonb_typeof(metadata->'year_built') = 'number'
                      AND metadata->>'year_built' ~ '^-?[0-9]+$'
                 THEN (metadata->>'year_built')::int END) AS year_built_min,
        MAX(CASE WHEN jsonb_typeof(metadata->'year_built') = 'number'
                      AND metadata->>'year_built' ~ '^-?[0-9]+$'
                 THEN (metadata->>'year_built')::int END) AS year_built_max,
        (SELECT address FROM projects WHERE id = %(project_id)s) AS project_address
    FROM m
"""


# Permissions a caller needs for each agent tool (ADR 0002: tools inherit module permissions).
TOOL_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "vector_search": ("chat.ask",),
    "sql_query": ("chat.ask",),
    "carbon_summary": ("chat.ask", "carbon.read"),
}


def _build_tools(
    conn: Connection, tenant: TenantContext, project_id: int, permissions: frozenset[str] | None = None
) -> list[BaseTool]:
    """Build the agent tools for one request, bound to that request's connection, tenant and project.

    `tenant` and `project_id` come from the authenticated request only. They are captured by the
    closures below and are never part of a tool's argument schema, so the model cannot choose
    the scope. Every tool call runs fixed, parameterized SQL in its own read-only tenant
    transaction (row-level security) with a statement timeout; no model-written SQL is executed.
    """
    if not isinstance(tenant, TenantContext):
        msg = "Agent tools need the request's TenantContext."
        raise TypeError(msg)
    bound_project_id = int(project_id)
    max_rows = int(settings.AGENT_TOOL_MAX_ROWS)

    @tool("vector_search", args_schema=ToolQuery)
    def vector_search(query: str) -> str:
        """Retrieve semantically similar chunks (pgvector) for narrative questions."""
        query_embedding = embed_text(query)  # before the transaction: no DB work while encoding
        rows: list[dict[str, Any]] = []
        with _read_only_tool_tx(conn, tenant):
            result, distances_available = _search_project_chunks(
                conn, bound_project_id, query_embedding, limit=int(settings.AGENT_RETRIEVAL_TOP_K)
            )
        for row in result:
            rows.append(
                {
                    "id": int(row["id"]),
                    "text": str(row["text"]),
                    "metadata": json_value(row["metadata"], {}),
                    "distance": float(row["distance"]) if distances_available else None,
                }
            )

        response_payload = {
            "results": rows,
            "sources": [{"type": "chunk", "id": item["id"]} for item in rows],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    @tool("sql_query", args_schema=ToolQuery)
    def sql_query(query: str) -> str:
        """Compute structured project metrics (floor area, volume, construction years, address,
        cadastral surface) from the current project's data. The query text is not executed."""
        with _read_only_tool_tx(conn, tenant):
            row = conn.execute(_SQL_METRICS_QUERY, {"project_id": bound_project_id}).fetchone()
        row = row or {}

        def _number(value: Any) -> float | None:
            return float(value) if value is not None else None

        geo_surface = _number(row.get("geoportail_surface_m2"))
        response_payload = {
            "query": query,
            "metrics": {
                "total_floor_area_m2": _number(row.get("total_floor_area_m2")) or 0.0,
                "total_volume_m3": _number(row.get("total_volume_m3")) or 0.0,
                "project_address": str(row["project_address"]) if row.get("project_address") else None,
                "geoportail_surface_m2": geo_surface if geo_surface and geo_surface > 0 else None,
                "year_built_min": row.get("year_built_min"),
                "year_built_max": row.get("year_built_max"),
            },
            "sources": [{"type": "sql_metrics", "project_id": bound_project_id}],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    @tool("carbon_summary", args_schema=ToolQuery)
    def carbon_summary(query: str) -> str:
        """Aggregate embodied carbon results by material from carbon_reports."""
        with _read_only_tool_tx(conn, tenant):
            rows = conn.execute(
                """
                SELECT material, SUM(volume_m3) AS total_volume_m3, SUM(carbon_kgco2e) AS total_carbon_kgco2e
                FROM carbon_reports
                WHERE project_id = %s
                GROUP BY material
                ORDER BY total_carbon_kgco2e DESC
                LIMIT %s
                """,
                (bound_project_id, max_rows),
            ).fetchall()
        summary = [
            {
                "material": str(row["material"]),
                "total_volume_m3": float(row["total_volume_m3"]),
                "total_carbon_kgco2e": float(row["total_carbon_kgco2e"]),
            }
            for row in rows
        ]
        response_payload = {
            "query": query,
            "summary": summary,
            "sources": [{"type": "carbon_report", "material": item["material"]} for item in summary],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    tools: list[BaseTool] = [vector_search, sql_query, carbon_summary]
    if permissions is None:
        return tools
    return [t for t in tools if all(p in permissions for p in TOOL_PERMISSIONS[t.name])]
