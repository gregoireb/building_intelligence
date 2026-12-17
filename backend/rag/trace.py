"""Generation trace of one chat answer: what the LLM provider reported and which tools ran.

The trace is turned into the answer's provenance record (`backend.core.provenance`). It only
reads LangChain message objects; it never calls a model.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

ReplyKind = Literal["llm_answer", "canned", "refusal", "error"]

# Provider finish reasons meaning the model refused to produce the content.
REFUSAL_FINISH_REASONS = frozenset({"refusal", "content_filter"})


def text_sha256(text: str) -> str:
    """SHA-256 (hex) of a text, UTF-8 encoded."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def reported_model(message: AIMessage) -> str | None:
    """Model id the provider reported for one completion (None when not reported)."""
    metadata = message.response_metadata or {}
    for key in ("model_name", "model"):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def finish_reason(message: AIMessage) -> str | None:
    """Provider finish/stop reason of one completion."""
    metadata = message.response_metadata or {}
    for key in ("stop_reason", "finish_reason"):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def is_refusal(message: AIMessage) -> bool:
    """True when the provider says the model refused (Anthropic `refusal`, `content_filter`)."""
    return (finish_reason(message) or "") in REFUSAL_FINISH_REASONS


def _bounded_args(args: Any, limit: int = 2000) -> Any:
    """Tool-call arguments, truncated when serialized they exceed `limit` characters."""
    try:
        serialized = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {"repr": str(args)[:limit]}
    if len(serialized) <= limit:
        return args
    return {"truncated": serialized[:limit]}


def new_trace() -> dict[str, Any]:
    """Empty trace; `add_messages` fills it."""
    return {
        "models_reported": [],
        "llm_calls": 0,
        "finish_reason": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "tool_calls": [],
        "retrieved_chunks": [],
        "prompts": [],
    }


def add_messages(trace: dict[str, Any], messages: Iterable[BaseMessage]) -> dict[str, Any]:
    """Record the LLM completions and tool calls of `messages` into `trace` (in place)."""
    seen_chunks = {item["id"] for item in trace["retrieved_chunks"]}
    for message in messages:
        if isinstance(message, AIMessage):
            trace["llm_calls"] += 1
            model = reported_model(message)
            if model and model not in trace["models_reported"]:
                trace["models_reported"].append(model)
            trace["finish_reason"] = finish_reason(message)
            usage = getattr(message, "usage_metadata", None) or {}
            trace["usage"]["input_tokens"] += int(usage.get("input_tokens") or 0)
            trace["usage"]["output_tokens"] += int(usage.get("output_tokens") or 0)
            for call in message.tool_calls or []:
                trace["tool_calls"].append({"name": call.get("name"), "args": _bounded_args(call.get("args"))})
        elif isinstance(message, ToolMessage):
            for chunk in _tool_result_chunks(message):
                if chunk["id"] not in seen_chunks:
                    seen_chunks.add(chunk["id"])
                    trace["retrieved_chunks"].append(chunk)
    return trace


def add_retrieved_rows(trace: dict[str, Any], rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Record chunks retrieved outside a tool (grounded fallback) into `trace` (in place)."""
    seen_chunks = {item["id"] for item in trace["retrieved_chunks"]}
    for row in rows:
        chunk = _chunk_fingerprint(row)
        if chunk and chunk["id"] not in seen_chunks:
            seen_chunks.add(chunk["id"])
            trace["retrieved_chunks"].append(chunk)
    return trace


def _chunk_fingerprint(row: dict[str, Any]) -> dict[str, Any] | None:
    try:
        chunk_id = int(row["id"])
    except (KeyError, TypeError, ValueError):
        return None
    distance = row.get("distance")
    return {
        "id": chunk_id,
        "sha256": text_sha256(str(row.get("text") or "")),
        "distance": float(distance) if isinstance(distance, (int, float)) else None,
    }


def _tool_result_chunks(message: ToolMessage) -> list[dict[str, Any]]:
    """Chunks returned by a `vector_search` tool call, with the hash of their text at answer time."""
    try:
        payload = json.loads(str(message.content))
    except json.JSONDecodeError:
        return []
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return []
    return [chunk for item in results if isinstance(item, dict) and (chunk := _chunk_fingerprint(item))]
