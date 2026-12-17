"""LangGraph ReAct tool-calling chain for project Q&A."""

from __future__ import annotations

import json
import logging
from collections.abc import Set
from typing import Any

import psycopg
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.prebuilt import create_react_agent

from backend.core.config import settings
from backend.db.database import Connection, json_value
from backend.db.modules import enabled_module_keys
from backend.db.tenancy import TenantContext, tenant_tx
from backend.rag.embedder import embed_text
from backend.rag.llm import get_chat_model
from backend.modules import registry
from backend.modules.base import ToolContext
from backend.rag.prompts import AGENT_SYSTEM_PROMPT
from backend.rag.tooling import read_only_tool_tx as _read_only_tool_tx
from backend.rag.tooling import search_project_chunks as _search_project_chunks

logger = logging.getLogger(__name__)


def run_chat_graph(
    conn: Connection,
    project_id: int,
    question: str,
    tenant: TenantContext,
    permissions: frozenset[str] | None = None,
    modules: Set[str] | None = None,
) -> dict[str, Any]:
    """Run a tool-calling ReAct agent and return response plus sources.

    `tenant` and `project_id` come from the authenticated request. No transaction is held while
    the model runs: each tool call opens its own short read-only `tenant_tx`. `permissions` are
    the caller's effective permissions on the project (ADR 0002): tools whose permission is
    missing are not offered to the model. None (system jobs, eval harness) offers every tool of
    the enabled modules. `modules`: the tenant's enabled module keys (None: read from the DB).
    """
    _validate_connection(conn)

    tools = _build_tools(conn, tenant, project_id, permissions, modules)
    agent = create_react_agent(get_chat_model(), tools, prompt=AGENT_SYSTEM_PROMPT)
    # The project scope lives in the tool closures only; it is not exposed to the model.
    agent_input = {"messages": [{"role": "user", "content": question}]}
    result = agent.invoke(agent_input, {"recursion_limit": int(settings.AGENT_RECURSION_LIMIT)})

    messages = result.get("messages", [])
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
    return _apply_grounded_response_guard(conn, tenant, project_id, question, output)


def _apply_grounded_response_guard(
    conn: Connection,
    tenant: TenantContext,
    project_id: int,
    question: str,
    output: dict[str, Any],
) -> dict[str, Any]:
    """Use a generic fallback when the initial answer is ungrounded or lacks sources."""
    answer = str(output.get("response") or "").strip()
    sources = output.get("sources")
    has_sources = isinstance(sources, list) and len(sources) > 0
    if answer and has_sources and not _looks_hallucinated(answer):
        return output
    return _build_grounded_fallback_answer(conn, tenant, project_id, question)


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
    conn: Connection, tenant: TenantContext, project_id: int, question: str
) -> dict[str, Any]:
    query_embedding = embed_text(question)
    with _read_only_tool_tx(conn, tenant):
        rows, _ = _search_project_chunks(conn, project_id, query_embedding, limit=8)
        facts = _project_grounding_facts(conn, project_id)
    # The transaction is closed before the LLM call below.
    if not rows:
        return {
            "route": "grounded_fallback",
            "response": "I could not find enough project data to answer this question confidently.",
            "sources": [],
        }

    context_blocks: list[str] = []
    source_refs: list[dict[str, Any]] = []
    for row in rows:
        chunk_id = int(row["id"])
        source_refs.append({"type": "chunk", "id": chunk_id})
        text = str(row["text"]).strip()
        if text:
            context_blocks.append(f"[chunk {chunk_id}] {text}")

    prompt = (
        "You are answering a construction project question.\n"
        "Use only the provided chunk context.\n"
        "Use structured facts when available.\n"
        "If context is insufficient, say so clearly.\n"
        "Do not invent APIs, tools, URLs, or external references.\n"
        "Keep the answer concise and factual.\n\n"
        f"Question: {question}\n\n"
        f"Structured facts:\n{facts}\n\n"
        "Context:\n"
        + "\n\n".join(context_blocks)
    )
    completion = get_chat_model().invoke(
        [SystemMessage(content="Answer strictly from context."), HumanMessage(content=prompt)]
    )
    grounded_answer = _message_text(completion).strip()
    if not grounded_answer:
        grounded_answer = "I could not derive a reliable answer from the available project context."

    deduped_sources: list[dict[str, Any]] = []
    seen = set()
    for item in source_refs:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            deduped_sources.append(item)

    return {
        "route": "grounded_fallback",
        "response": grounded_answer,
        "sources": deduped_sources,
    }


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


def _build_tools(
    conn: Connection,
    tenant: TenantContext,
    project_id: int,
    permissions: frozenset[str] | None = None,
    modules: Set[str] | None = None,
) -> list[BaseTool]:
    """Build the agent tools for one request from the tenant's enabled modules (ADR 0003).

    `tenant` and `project_id` come from the authenticated request only. They are captured by the
    tool closures (`ToolContext`) and are never part of a tool's argument schema, so the model
    cannot choose the scope. Every tool call runs fixed, parameterized SQL in its own read-only
    tenant transaction (row-level security) with a statement timeout; no model-written SQL runs.

    `modules`: the tenant's enabled module keys; None reads them from `tenant_modules`. A tool is
    offered only when its module is enabled and, when `permissions` is given, the caller holds
    every permission of its `ToolSpec`.
    """
    if not isinstance(tenant, TenantContext):
        msg = "Agent tools need the request's TenantContext."
        raise TypeError(msg)
    if modules is None:
        with tenant_tx(conn, tenant, read_only=True):
            modules = enabled_module_keys(conn)
    context = ToolContext(conn=conn, tenant=tenant, project_id=int(project_id))
    return [
        spec.factory(context)
        for spec in registry.tool_specs(modules)
        if permissions is None or all(p in permissions for p in spec.permissions)
    ]
