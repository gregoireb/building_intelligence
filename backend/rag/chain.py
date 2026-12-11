"""LangGraph ReAct tool-calling chain for project Q&A."""

from __future__ import annotations

import json
import logging
from typing import Any

import psycopg
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import create_react_agent

from backend.core.config import settings
from backend.db.database import Connection, json_value, search_similar_chunks
from backend.rag.embedder import embed_text
from backend.rag.llm import get_chat_model
from backend.rag.prompts import AGENT_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


def run_chat_graph(conn: Connection, project_id: int, question: str) -> dict[str, Any]:
    """Run a tool-calling ReAct agent and return response plus sources."""
    _validate_connection(conn)

    tools = _build_tools(conn, project_id)
    agent = create_react_agent(get_chat_model(), tools, prompt=AGENT_SYSTEM_PROMPT)
    agent_input = {"messages": [{"role": "user", "content": f"project_id={project_id}\nquestion={question}"}]}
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
    return _apply_grounded_response_guard(conn, project_id, question, output)


def _apply_grounded_response_guard(
    conn: Connection,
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
    return _build_grounded_fallback_answer(conn, project_id, question)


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


def _build_grounded_fallback_answer(conn: Connection, project_id: int, question: str) -> dict[str, Any]:
    rows = _retrieve_project_chunks_for_question(conn, project_id, question, limit=8)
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

    facts = _project_grounding_facts(conn, project_id)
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


def _retrieve_project_chunks_for_question(
    conn: Connection,
    project_id: int,
    question: str,
    limit: int = 8,
) -> list[dict[str, Any]]:
    query_embedding = embed_text(question)
    try:
        return search_similar_chunks(conn, project_id, query_embedding, limit=limit)
    except psycopg.Error:
        logger.warning("Vector search failed; falling back to most recent chunks.", exc_info=True)
        return conn.execute(
            """
            SELECT id, text, metadata
            FROM chunks
            WHERE project_id = %s
            ORDER BY id DESC
            LIMIT %s
            """,
            (project_id, int(limit)),
        ).fetchall()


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


def _build_tools(conn: Connection, default_project_id: int):
    """Build tool callables bound to the current request connection/project."""

    @tool("vector_search")
    def vector_search(query: str, project_id: int | None = None) -> str:
        """Retrieve semantically similar chunks (pgvector) for narrative questions."""
        current_project_id = project_id if project_id is not None else default_project_id
        query_embedding = embed_text(query)
        rows: list[dict[str, Any]] = []
        try:
            result = search_similar_chunks(conn, current_project_id, query_embedding, limit=8)
            distances_available = True
        except psycopg.Error:
            logger.warning("Vector search failed; falling back to most recent chunks.", exc_info=True)
            result = conn.execute(
                """
                SELECT id, text, metadata
                FROM chunks
                WHERE project_id = %s
                ORDER BY id DESC
                LIMIT 8
                """,
                (current_project_id,),
            ).fetchall()
            distances_available = False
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

    @tool("sql_query")
    def sql_query(query: str, project_id: int | None = None) -> str:
        """Compute structured project metrics from chunk metadata and project context."""
        current_project_id = project_id if project_id is not None else default_project_id

        chunk_rows = conn.execute(
            "SELECT metadata FROM chunks WHERE project_id = %s",
            (current_project_id,),
        ).fetchall()

        total_floor_area = 0.0
        total_volume = 0.0
        year_values: list[int] = []
        geo_surface = 0.0

        for row in chunk_rows:
            metadata = json_value(row["metadata"], {})
            if not isinstance(metadata, dict):
                continue
            for key in ("floor_area_m2", "area_m2", "surface_m2"):
                value = metadata.get(key)
                if isinstance(value, (int, float)):
                    total_floor_area += float(value)
            volume = metadata.get("volume_m3")
            if isinstance(volume, (int, float)):
                total_volume += float(volume)
            year_built = metadata.get("year_built")
            if isinstance(year_built, int):
                year_values.append(year_built)

        project_row = conn.execute(
            "SELECT address FROM projects WHERE id = %s",
            (current_project_id,),
        ).fetchone()

        api_rows = conn.execute(
            "SELECT metadata FROM chunks WHERE project_id = %s AND source_type = 'api'",
            (current_project_id,),
        ).fetchall()
        for row in api_rows:
            metadata = json_value(row["metadata"], {})
            if isinstance(metadata, dict):
                value = metadata.get("surface_m2")
                if isinstance(value, (int, float)):
                    geo_surface += float(value)

        response_payload = {
            "query": query,
            "metrics": {
                "total_floor_area_m2": total_floor_area,
                "total_volume_m3": total_volume,
                "project_address": (
                    str(project_row["address"]) if project_row and project_row["address"] else None
                ),
                "geoportail_surface_m2": geo_surface if geo_surface > 0 else None,
                "year_built_min": min(year_values) if year_values else None,
                "year_built_max": max(year_values) if year_values else None,
            },
            "sources": [{"type": "sql_metrics", "project_id": current_project_id}],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    @tool("carbon_summary")
    def carbon_summary(query: str, project_id: int | None = None) -> str:
        """Aggregate embodied carbon results by material from carbon_reports."""
        current_project_id = project_id if project_id is not None else default_project_id
        rows = conn.execute(
            """
            SELECT material, SUM(volume_m3) AS total_volume_m3, SUM(carbon_kgco2e) AS total_carbon_kgco2e
            FROM carbon_reports
            WHERE project_id = %s
            GROUP BY material
            ORDER BY total_carbon_kgco2e DESC
            """,
            (current_project_id,),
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

    return [vector_search, sql_query, carbon_summary]
