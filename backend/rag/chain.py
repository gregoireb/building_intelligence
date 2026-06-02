"""LangGraph ReAct tool-calling chain for project Q&A."""

from __future__ import annotations

import json
import logging
import re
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
            tool_choice="auto" if self._tools else "none",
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

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Support both direct invoke-style calls and LangGraph dynamic model resolution."""
        if len(args) >= 2:
            # LangGraph dynamic model path: callable(state, runtime) -> runnable/model.
            return self
        if len(args) == 1:
            return self.invoke(args[0], kwargs.get("config"))
        return self


def run_chat_graph(conn: sqlite3.Connection, project_id: int, question: str) -> dict[str, Any]:
    """Run a tool-calling ReAct agent and return response plus sources."""
    _validate_connection(conn)

    tools = _build_tools(conn, project_id)
    messages = _invoke_react_agent(
        tools=tools,
        project_id=project_id,
        question=question,
        system_prompt=AGENT_SYSTEM_PROMPT,
    )
    output = _agent_output_from_messages(messages)

    # If the model skipped tools, force one retry with an explicit tool-call requirement.
    if output["route"] == "vector_search" and not output["sources"]:
        retry_prompt = (
            f"{AGENT_SYSTEM_PROMPT} Before your final answer, you MUST call at least one tool."
        )
        retry_messages = _invoke_react_agent(
            tools=tools,
            project_id=project_id,
            question=question,
            system_prompt=retry_prompt,
        )
        retry_output = _agent_output_from_messages(retry_messages)
        if retry_output["sources"]:
            output = retry_output

    return _apply_grounded_response_guard(conn, project_id, question, output)


def _invoke_react_agent(
    tools: list[Any],
    project_id: int,
    question: str,
    system_prompt: str,
) -> list[Any]:
    """Invoke LangGraph ReAct agent once and return produced message objects."""
    try:
        # LangGraph 1.x uses state_modifier; some installed variants still expect prompt.
        agent = create_react_agent(
            _get_model(),
            tools,
            state_modifier=system_prompt,
        )
    except TypeError:
        agent = create_react_agent(
            _get_model(),
            tools,
            prompt=system_prompt,
        )
    agent_input = {"messages": [{"role": "user", "content": f"project_id={project_id}\nquestion={question}"}]}
    result = agent.invoke(agent_input, {"recursion_limit": int(settings.AGENT_RECURSION_LIMIT)})
    return result.get("messages", [])


def _agent_output_from_messages(messages: list[Any]) -> dict[str, Any]:
    """Extract route, answer text, and deduplicated sources from agent messages."""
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


def _apply_grounded_response_guard(
    conn: sqlite3.Connection,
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


def _build_grounded_fallback_answer(conn: sqlite3.Connection, project_id: int, question: str) -> dict[str, Any]:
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
        metadata: dict[str, Any] = {}
        try:
            parsed_metadata = json.loads(str(row["metadata"]))
            if isinstance(parsed_metadata, dict):
                metadata = parsed_metadata
        except (json.JSONDecodeError, TypeError):
            metadata = {}

        distance_value = None
        if "distance" in row.keys() and isinstance(row["distance"], (int, float)):
            distance_value = float(row["distance"])

        source_refs.append(
            {
                "type": "chunk",
                "id": chunk_id,
                "source_type": str(row["source_type"]) if "source_type" in row.keys() else "chunk",
                "text": str(row["text"]).strip(),
                "metadata": metadata,
                "distance": distance_value,
            }
        )
        text = str(row["text"]).strip()
        if text:
            context_blocks.append(f"[chunk {chunk_id}] {text}")

    facts = _project_grounding_facts(conn, project_id)
    prompt = (
        "You are answering a construction project question.\n"
        "Use only the provided chunk context and structured facts.\n"
        "Provide the best possible answer from available evidence first.\n"
        "If details are missing, explicitly state which parts are unknown.\n"
        "Write naturally and directly.\n"
        "Do not start with phrases like 'Based on the provided context' or 'From the context'.\n"
        "Do not invent APIs, tools, URLs, or external references.\n"
        "Keep the answer concise and factual.\n\n"
        f"Question: {question}\n\n"
        f"Structured facts:\n{facts}\n\n"
        "Context:\n"
        + "\n\n".join(context_blocks)
    )
    completion = _get_model()._client.chat.completions.create(
        model=settings.GROQ_MODEL,
        messages=[
            {"role": "system", "content": "Answer strictly from context."},
            {"role": "user", "content": prompt},
        ],
        temperature=0,
        tool_choice="none",
    )
    grounded_answer = (completion.choices[0].message.content or "").strip()
    grounded_answer = _strip_generic_leadin(grounded_answer)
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


def _strip_generic_leadin(answer: str) -> str:
    """Remove repetitive boilerplate lead-ins to keep answers natural."""
    if not answer:
        return answer
    compact = re.sub(r"\s+", " ", answer).strip()
    patterns = (
        r"^based on (the )?(provided )?context[:,]?\s*",
        r"^from (the )?(provided )?context[:,]?\s*",
        r"^according to (the )?(provided )?context[:,]?\s*",
    )
    for pattern in patterns:
        compact = re.sub(pattern, "", compact, flags=re.IGNORECASE)
    return compact.strip()


def _project_grounding_facts(conn: sqlite3.Connection, project_id: int) -> str:
    """Build lightweight structured facts from project chunk metadata."""
    rows = conn.execute(
        """
        SELECT metadata
        FROM chunks
        WHERE project_id = ? AND source_type = 'ifc'
        """,
        (project_id,),
    ).fetchall()
    material_volume: dict[str, float] = {}
    total_volume = 0.0
    for row in rows:
        try:
            metadata = json.loads(str(row["metadata"]))
        except json.JSONDecodeError:
            continue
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
    conn: sqlite3.Connection,
    project_id: int,
    question: str,
    limit: int = 8,
) -> list[sqlite3.Row]:
    has_embeddings = _project_has_embeddings(conn, project_id)
    if not has_embeddings:
        return conn.execute(
            """
            SELECT id, source_type, text, metadata
            FROM chunks
            WHERE project_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (project_id, int(limit)),
        ).fetchall()

    query_embedding = embed_text(question)
    try:
        vector_blob = sqlite_vec.serialize_float32(query_embedding)
        rows = conn.execute(
            """
            SELECT c.id, c.source_type, c.text, c.metadata, vec_distance_cosine(e.embedding, ?) AS distance
            FROM chunk_embeddings e
            JOIN chunks c ON c.id = e.chunk_id
            WHERE c.project_id = ?
            ORDER BY distance ASC
            LIMIT ?
            """,
            (vector_blob, project_id, int(limit)),
        ).fetchall()
        if rows:
            return rows
    except sqlite3.Error:
        pass

    return conn.execute(
        """
        SELECT id, source_type, text, metadata
        FROM chunks
        WHERE project_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (project_id, int(limit)),
    ).fetchall()


def _project_has_embeddings(conn: sqlite3.Connection, project_id: int) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM chunk_embeddings e
        JOIN chunks c ON c.id = e.chunk_id
        WHERE c.project_id = ?
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    return row is not None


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
        rows: list[dict[str, Any]] = []
        if _project_has_embeddings(conn, current_project_id):
            query_embedding = embed_text(query)
            try:
                vector_blob = sqlite_vec.serialize_float32(query_embedding)
                result = conn.execute(
                    """
                    SELECT c.id, c.source_type, c.text, c.metadata, vec_distance_cosine(e.embedding, ?) AS distance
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
                            "source_type": str(row["source_type"]),
                            "text": str(row["text"]),
                            "metadata": json.loads(row["metadata"]),
                            "distance": float(row["distance"]),
                        }
                    )
            except sqlite3.Error:
                rows = []

        if not rows:
            fallback = conn.execute(
                """
                SELECT id, source_type, text, metadata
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
                        "source_type": str(row["source_type"]),
                        "text": str(row["text"]),
                        "metadata": json.loads(row["metadata"]),
                        "distance": None,
                    }
                )

        response_payload = {
            "results": rows,
            "sources": [
                {
                    "type": "chunk",
                    "id": item["id"],
                    "source_type": item["source_type"],
                    "text": item["text"],
                    "metadata": item["metadata"],
                    "distance": item["distance"],
                }
                for item in rows
            ],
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
