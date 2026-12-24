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
from backend.db.corpora import CORPUS_CHUNK_SOURCE_TYPE, citation_label
from backend.db.database import Connection, json_value
from backend.db.modules import enabled_module_keys
from backend.db.tenancy import TenantContext, tenant_tx
from backend.rag.answer_policy import (
    EMPTY_COMPLETION,
    LOW_RELEVANCE,
    Evidence,
    abstention,
    collect_agent_evidence,
    evaluate_answer,
    parse_support_verdict,
    retrieval_gate,
    rows_evidence,
)
from backend.rag.embedder import embed_text
from backend.rag.llm import get_chat_model
from backend.rag.prompts import (
    AGENT_SYSTEM_PROMPT,
    EMPTY_COMPLETION_REPLY,
    GROUNDED_FALLBACK_SYSTEM_PROMPT,
    GROUNDED_FALLBACK_TEMPLATE,
    LOW_RELEVANCE_REPLY,
    MODEL_REFUSAL_REPLY,
    NO_PROJECT_DATA_REPLY,
    SUPPORT_CHECK_SYSTEM_PROMPT,
    SUPPORT_CHECK_TEMPLATE,
    SUPPORT_CHECK_PROMPT_VERSION,
    agent_prompt_info,
    grounded_fallback_prompt_info,
    support_check_prompt_info,
)
from backend.rag.trace import ReplyKind, add_messages, add_retrieved_rows, is_refusal, new_trace
from backend.modules import registry
from backend.modules.base import ToolContext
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
    """Run a tool-calling ReAct agent and return response, sources and a generation trace.

    `generation` describes how the reply was produced (reply kind, models reported by the
    provider, LLM calls, tool calls, prompt versions, retrieved chunk hashes) and, under
    `answer_support`, the answer policy's status and checks (`backend.rag.answer_policy`); the
    API turns it into the answer's provenance record.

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
    evidence = collect_agent_evidence(messages)
    return _apply_grounded_response_guard(conn, tenant, project_id, question, output, trace, evidence)


def _with_generation(
    output: dict[str, Any],
    trace: dict[str, Any],
    reply_kind: ReplyKind,
    support: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach the generation trace, how the reply text was produced and its answer support."""
    generation = {**trace, "reply_kind": reply_kind}
    if support is not None:
        generation["answer_support"] = support
    return {**output, "generation": generation}


def _finalize_answer(
    question: str,
    output: dict[str, Any],
    trace: dict[str, Any],
    evidence: Evidence,
) -> dict[str, Any]:
    """Apply the deterministic answer policy (and the optional advisory LLM check) to an LLM answer."""
    answer, support = evaluate_answer(
        str(output.get("response") or ""),
        question,
        evidence,
        max_distance=float(settings.ANSWER_ABSTAIN_MAX_DISTANCE),
        number_check=bool(settings.ANSWER_NUMBER_CHECK),
    )
    if settings.ANSWER_LLM_SUPPORT_CHECK:
        support["llm_check"] = _llm_support_check(answer, evidence, support, trace)
    return _with_generation({**output, "response": answer}, trace, "llm_answer", support)


def _llm_support_check(
    answer: str, evidence: Evidence, support: dict[str, Any], trace: dict[str, Any]
) -> dict[str, Any]:
    """Advisory LLM grading of the answer against its sources; never changes the status."""
    cited = support.get("cited_chunk_ids") or list(evidence.chunks)
    blocks = [f"[chunk {cid}] {evidence.chunks[cid]}" for cid in cited if evidence.chunks.get(cid)]
    blocks += evidence.data_texts
    result: dict[str, Any] = {"advisory": True, "prompt_version": SUPPORT_CHECK_PROMPT_VERSION}
    if not blocks:
        return {**result, "verdict": "skipped", "detail": "no source text"}
    trace["prompts"].append(support_check_prompt_info())
    prompt = SUPPORT_CHECK_TEMPLATE.format(sources="\n\n".join(blocks), answer=answer)
    try:
        completion = get_chat_model().invoke(
            [SystemMessage(content=SUPPORT_CHECK_SYSTEM_PROMPT), HumanMessage(content=prompt)]
        )
    except Exception:  # advisory: a failing check never fails the answer
        logger.warning("Advisory LLM support check failed.", exc_info=True)
        return {**result, "verdict": "error"}
    if isinstance(completion, AIMessage):
        # Count the call without letting its finish reason replace the answer's.
        finish = trace.get("finish_reason")
        add_messages(trace, [completion])
        trace["finish_reason"] = finish
    return {**result, "verdict": parse_support_verdict(_message_text(completion))}


def _apply_grounded_response_guard(
    conn: Connection,
    tenant: TenantContext,
    project_id: int,
    question: str,
    output: dict[str, Any],
    trace: dict[str, Any] | None = None,
    evidence: Evidence | None = None,
) -> dict[str, Any]:
    """Use the grounded fallback when the agent's answer is ungrounded, lacks sources or evidence.

    Evidence (answer policy): at least one retrieved chunk within `ANSWER_ABSTAIN_MAX_DISTANCE`
    or a structured tool that returned data. Without it the agent's text is discarded; the
    fallback retrieves for the question itself and abstains when that finds nothing either.
    """
    trace = trace if trace is not None else new_trace()
    evidence = evidence if evidence is not None else Evidence()
    answer = str(output.get("response") or "").strip()
    sources = output.get("sources")
    has_sources = isinstance(sources, list) and len(sources) > 0
    has_evidence = retrieval_gate(evidence, float(settings.ANSWER_ABSTAIN_MAX_DISTANCE))["passed"]
    if answer and has_sources and has_evidence and not _looks_hallucinated(answer):
        return _finalize_answer(question, output, trace, evidence)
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
    evidence = rows_evidence(rows, facts)
    gate = retrieval_gate(evidence, float(settings.ANSWER_ABSTAIN_MAX_DISTANCE))
    if not gate["passed"]:
        # Abstain (answer policy): fixed text, no language model is asked for an answer.
        reply = LOW_RELEVANCE_REPLY if gate["reason"] == LOW_RELEVANCE else NO_PROJECT_DATA_REPLY
        return _with_generation(
            {"route": "grounded_fallback", "response": reply, "sources": []}, trace, "canned", abstention(gate)
        )
    # Only chunks that passed the relevance gate are given to the model.
    admissible = set(evidence.admissible_chunk_ids(float(settings.ANSWER_ABSTAIN_MAX_DISTANCE)))
    rows = [row for row in rows if int(row["id"]) in admissible]
    evidence = rows_evidence(rows, facts)

    context_blocks: list[str] = []
    source_refs: list[dict[str, Any]] = []
    for row in rows:
        chunk_id = int(row["id"])
        corpus = row.get("corpus")
        text = str(row["text"]).strip()
        if corpus:
            source_refs.append({"type": CORPUS_CHUNK_SOURCE_TYPE, "id": chunk_id, "corpus": corpus})
            label = f"[chunk {chunk_id} | {citation_label(corpus)}]"
        else:
            source_refs.append({"type": "chunk", "id": chunk_id})
            label = f"[chunk {chunk_id}]"
        if text:
            context_blocks.append(f"{label} {text}")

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
    if not grounded_answer:
        return _with_generation(
            {"route": "grounded_fallback", "response": EMPTY_COMPLETION_REPLY, "sources": []},
            trace,
            "canned",
            abstention(EMPTY_COMPLETION),
        )

    deduped_sources: list[dict[str, Any]] = []
    seen = set()
    for item in source_refs:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            deduped_sources.append(item)

    return _finalize_answer(
        question,
        {"route": "grounded_fallback", "response": grounded_answer, "sources": deduped_sources},
        trace,
        evidence,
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
    context = ToolContext(conn=conn, tenant=tenant, project_id=int(project_id), modules=frozenset(modules))
    return [
        spec.factory(context)
        for spec in registry.tool_specs(modules)
        if permissions is None or all(p in permissions for p in spec.permissions)
    ]
