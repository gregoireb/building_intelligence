"""LangGraph ReAct tool-calling chain for project Q&A."""

from __future__ import annotations

import json
import logging
import sqlite3
from functools import lru_cache
from typing import Any

from groq import Groq
import sqlite_vec
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import create_react_agent

from backend.core.config import settings
from backend.rag.embedder import embed_text
from backend.rag.prompts import AGENT_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


class _GroqToolCallingModel:
    """Minimal LangGraph-compatible tool-calling chat model backed by Groq SDK."""

    def __init__(
        self,
        client: Groq,
        model_name: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> None:
        self._client = client
        self._model_name = model_name
        self._tools = tools or []

    def bind_tools(self, tools: list[Any], **_kwargs: Any) -> "_GroqToolCallingModel":
        bound = [_tool_to_openai_dict(item) for item in tools]
        return _GroqToolCallingModel(
            client=self._client,
            model_name=self._model_name,
            tools=bound,
        )

    def invoke(self, messages: Any, _config: Any | None = None) -> AIMessage:
        if isinstance(messages, dict):
            sequence = messages.get("messages", [])
        else:
            sequence = messages

        payload = _to_groq_messages(sequence)
        completion = self._client.chat.completions.create(
            model=self._model_name,
            messages=payload,
            tools=self._tools or None,
            tool_choice="auto" if self._tools else None,
            temperature=0,
        )
        message = completion.choices[0].message
        tool_calls: list[dict[str, Any]] = []
        for tool_call in message.tool_calls or []:
            arguments = tool_call.function.arguments or "{}"
            try:
                parsed_args = json.loads(arguments)
            except json.JSONDecodeError:
                parsed_args = {}
            tool_calls.append(
                {
                    "id": tool_call.id,
                    "name": tool_call.function.name,
                    "args": parsed_args,
                    "type": "tool_call",
                }
            )
        return AIMessage(content=message.content or "", tool_calls=tool_calls)

    __call__ = invoke


def run_chat_graph(conn: sqlite3.Connection, project_id: int, question: str) -> dict[str, Any]:
    """Run a tool-calling ReAct agent and return response plus sources."""
    _validate_connection(conn)

    tools = _build_tools(conn, project_id)
    agent = create_react_agent(
        _get_model(),
        tools,
        state_modifier=AGENT_SYSTEM_PROMPT,
    )
    agent_input = {"messages": [{"role": "user", "content": f"project_id={project_id}\nquestion={question}"}]}
    result = agent.invoke(agent_input, {"recursion_limit": int(settings.AGENT_RECURSION_LIMIT)})

    messages = result.get("messages", [])
    response = ""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and isinstance(message.content, str) and message.content.strip():
            response = message.content.strip()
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

    return {
        "route": route,
        "response": response,
        "sources": deduped_sources,
    }


@lru_cache(maxsize=1)
def _get_model() -> _GroqToolCallingModel:
    """Singleton Groq-backed tool-calling chat model adapter."""
    return _GroqToolCallingModel(
        client=Groq(api_key=settings.GROQ_API_KEY),
        model_name=settings.GROQ_MODEL,
    )


def _validate_connection(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("SELECT 1")
    except sqlite3.Error as exc:
        raise RuntimeError("Database connection is closed or invalid.") from exc


def _build_tools(conn: sqlite3.Connection, default_project_id: int):
    """Build tool callables bound to the current request connection/project."""

    @tool("vector_search")
    def vector_search(query: str, project_id: int | None = None) -> str:
        """Retrieve semantically similar chunks from sqlite-vec for narrative questions."""
        current_project_id = project_id if project_id is not None else default_project_id
        query_embedding = embed_text(query)
        rows: list[dict[str, Any]] = []
        try:
            vector_blob = sqlite_vec.serialize_float32(query_embedding)
            result = conn.execute(
                """
                SELECT c.id, c.text, c.metadata, vec_distance_cosine(e.embedding, ?) AS distance
                FROM chunk_embeddings e
                JOIN chunks c ON c.id = e.chunk_id
                WHERE c.project_id = ?
                ORDER BY distance ASC
                LIMIT 8
                """,
                (vector_blob, current_project_id),
            ).fetchall()
            for row in result:
                rows.append(
                    {
                        "id": int(row["id"]),
                        "text": str(row["text"]),
                        "metadata": json.loads(row["metadata"]),
                        "distance": float(row["distance"]),
                    }
                )
        except sqlite3.Error:
            fallback = conn.execute(
                """
                SELECT id, text, metadata
                FROM chunks
                WHERE project_id = ?
                ORDER BY id DESC
                LIMIT 8
                """,
                (current_project_id,),
            ).fetchall()
            for row in fallback:
                rows.append(
                    {
                        "id": int(row["id"]),
                        "text": str(row["text"]),
                        "metadata": json.loads(row["metadata"]),
                        "distance": None,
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
            "SELECT metadata FROM chunks WHERE project_id = ?",
            (current_project_id,),
        ).fetchall()

        total_floor_area = 0.0
        total_volume = 0.0
        year_values: list[int] = []
        geo_surface = 0.0

        for row in chunk_rows:
            metadata = json.loads(row["metadata"])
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
            "SELECT address FROM projects WHERE id = ?",
            (current_project_id,),
        ).fetchone()

        api_rows = conn.execute(
            "SELECT metadata FROM chunks WHERE project_id = ? AND source_type = 'api'",
            (current_project_id,),
        ).fetchall()
        for row in api_rows:
            metadata = json.loads(row["metadata"])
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
            WHERE project_id = ?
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


def _to_groq_messages(messages: list[Any]) -> list[dict[str, Any]]:
    """Convert LangChain/LangGraph message objects to Groq chat payload format."""
    converted: list[dict[str, Any]] = []
    for item in messages:
        role = getattr(item, "type", None)
        content = getattr(item, "content", "")

        if role == "human":
            converted.append({"role": "user", "content": str(content)})
            continue
        if role == "system":
            converted.append({"role": "system", "content": str(content)})
            continue
        if role == "tool":
            tool_call_id = getattr(item, "tool_call_id", None)
            name = getattr(item, "name", None)
            converted.append(
                {
                    "role": "tool",
                    "content": str(content),
                    "tool_call_id": tool_call_id,
                    "name": name,
                }
            )
            continue
        if role == "ai":
            tool_calls = getattr(item, "tool_calls", None) or []
            if tool_calls:
                rendered = []
                for call in tool_calls:
                    args = call.get("args", {})
                    rendered.append(
                        {
                            "id": call.get("id"),
                            "type": "function",
                            "function": {
                                "name": call.get("name"),
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }
                    )
                converted.append({"role": "assistant", "content": str(content), "tool_calls": rendered})
            else:
                converted.append({"role": "assistant", "content": str(content)})
            continue

        logger.warning("Unknown message type '%s'; coercing to user role.", role)
        converted.append({"role": "user", "content": str(content)})
    return converted


def _tool_to_openai_dict(item: Any) -> dict[str, Any]:
    """Build OpenAI-compatible tool schema dict from LangChain tool metadata."""
    tool_name = getattr(item, "name", None)
    description = getattr(item, "description", None) or ""
    args_schema = getattr(item, "args", None) or {}
    if not isinstance(args_schema, dict):
        args_schema = {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": str(tool_name),
            "description": str(description),
            "parameters": args_schema,
        },
    }
