"""Generation trace of chat answers (ticket #202): reported model, tool calls, non-LLM replies."""

from __future__ import annotations

import json

from langchain_core.messages import AIMessage, ToolMessage

from backend.db.database import create_chunk, create_project
from backend.rag import chain as chain_module
from backend.rag.chain import run_chat_graph
from backend.rag.llm import _mistral_model_class
from backend.rag.prompts import (
    AGENT_PROMPT_VERSION,
    GROUNDED_FALLBACK_PROMPT_VERSION,
    MODEL_REFUSAL_REPLY,
    NO_PROJECT_DATA_REPLY,
)
from backend.rag.trace import add_messages, new_trace, text_sha256


class _FakeAgent:
    def __init__(self, messages):
        self._messages = messages

    def invoke(self, _payload, _config=None):
        return {"messages": self._messages}


class _FakeModel:
    def __init__(self, reply: AIMessage):
        self.reply = reply

    def invoke(self, _messages):
        return self.reply


def _tool_call_message() -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": "vector_search", "args": {"query": "cracks level 2"}, "id": "t1"}],
        response_metadata={"model_name": "mistral-large-2411", "finish_reason": "tool_calls"},
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )


def _vector_result(chunk_id: int, text: str) -> ToolMessage:
    payload = {
        "results": [{"id": chunk_id, "text": text, "metadata": {"page": 2}, "distance": 0.25}],
        "sources": [{"type": "chunk", "id": chunk_id}],
    }
    return ToolMessage(content=json.dumps(payload), name="vector_search", tool_call_id="t1")


def test_trace_records_models_usage_tool_calls_and_chunk_hashes() -> None:
    final = AIMessage(
        content="Crack on level 2.",
        response_metadata={"model_name": "mistral-large-2411", "finish_reason": "stop"},
        usage_metadata={"input_tokens": 200, "output_tokens": 20, "total_tokens": 220},
    )
    trace = add_messages(new_trace(), [_tool_call_message(), _vector_result(5, "Crack observed."), final])

    assert trace["models_reported"] == ["mistral-large-2411"]
    assert trace["llm_calls"] == 2
    assert trace["finish_reason"] == "stop"
    assert trace["usage"] == {"input_tokens": 300, "output_tokens": 30}
    assert trace["tool_calls"] == [{"name": "vector_search", "args": {"query": "cracks level 2"}}]
    assert trace["retrieved_chunks"] == [{"id": 5, "sha256": text_sha256("Crack observed."), "distance": 0.25}]


def test_trace_reads_anthropic_model_key() -> None:
    message = AIMessage(content="x", response_metadata={"model": "claude-sonnet-5-5-20261001", "stop_reason": "end_turn"})
    trace = add_messages(new_trace(), [message])
    assert trace["models_reported"] == ["claude-sonnet-5-5-20261001"]
    assert trace["finish_reason"] == "end_turn"


def test_llm_answer_carries_generation_trace(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Trace")
    chunk_id = create_chunk(tenant_connection, project_id, None, "pdf", "Crack observed.", metadata={"page": 2})
    messages = [
        _tool_call_message(),
        _vector_result(chunk_id, "Crack observed."),
        AIMessage(content="A crack was observed on level 2.", response_metadata={"model_name": "mistral-large-2411"}),
    ]
    monkeypatch.setattr(chain_module, "create_react_agent", lambda *_a, **_k: _FakeAgent(messages))

    result = run_chat_graph(tenant_connection, project_id, "Cracks?", default_tenant)

    generation = result["generation"]
    assert generation["reply_kind"] == "llm_answer"
    assert generation["models_reported"] == ["mistral-large-2411"]
    assert generation["tool_calls"][0]["name"] == "vector_search"
    assert [p["version"] for p in generation["prompts"]] == [AGENT_PROMPT_VERSION]
    assert generation["retrieved_chunks"][0]["id"] == chunk_id


def test_no_project_data_reply_is_canned(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Empty")
    monkeypatch.setattr(chain_module, "create_react_agent", lambda *_a, **_k: _FakeAgent([AIMessage(content="")]))
    monkeypatch.setattr(chain_module, "embed_text", lambda _q: [0.0])
    monkeypatch.setattr(chain_module, "_search_project_chunks", lambda *_a, **_k: ([], False))

    result = run_chat_graph(tenant_connection, project_id, "Anything?", default_tenant)

    assert result["response"] == NO_PROJECT_DATA_REPLY
    assert result["generation"]["reply_kind"] == "canned"
    assert result["generation"]["llm_calls"] == 1  # the agent ran, its output was discarded


def test_agent_refusal_is_marked_refusal(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Refusal")
    refusal = AIMessage(content="", response_metadata={"model": "claude-x", "stop_reason": "refusal"})
    monkeypatch.setattr(chain_module, "create_react_agent", lambda *_a, **_k: _FakeAgent([refusal]))

    result = run_chat_graph(tenant_connection, project_id, "Something unsafe", default_tenant)

    assert result["response"] == MODEL_REFUSAL_REPLY
    assert result["sources"] == []
    assert result["generation"]["reply_kind"] == "refusal"
    assert result["generation"]["models_reported"] == ["claude-x"]


def test_grounded_fallback_records_its_prompt_and_refusal(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Fallback")
    rows = [{"id": 11, "text": "Moisture in basement.", "metadata": {}, "distance": 0.1}]
    monkeypatch.setattr(chain_module, "create_react_agent", lambda *_a, **_k: _FakeAgent([AIMessage(content="")]))
    monkeypatch.setattr(chain_module, "embed_text", lambda _q: [0.0])
    monkeypatch.setattr(chain_module, "_search_project_chunks", lambda *_a, **_k: (rows, True))

    answer = AIMessage(content="Moisture was found in the basement.", response_metadata={"model_name": "m-2"})
    monkeypatch.setattr(chain_module, "get_chat_model", lambda: _FakeModel(answer))
    result = run_chat_graph(tenant_connection, project_id, "Moisture?", default_tenant)
    generation = result["generation"]
    assert generation["reply_kind"] == "llm_answer"
    assert [p["version"] for p in generation["prompts"]][-1] == GROUNDED_FALLBACK_PROMPT_VERSION
    assert generation["retrieved_chunks"] == [{"id": 11, "sha256": text_sha256("Moisture in basement."), "distance": 0.1}]
    assert generation["models_reported"] == ["m-2"]

    refused = AIMessage(content="", response_metadata={"stop_reason": "refusal"})
    monkeypatch.setattr(chain_module, "get_chat_model", lambda: _FakeModel(refused))
    result = run_chat_graph(tenant_connection, project_id, "Moisture?", default_tenant)
    assert result["generation"]["reply_kind"] == "refusal"
    assert result["response"] == MODEL_REFUSAL_REPLY


def test_mistral_model_reports_the_model_id_returned_by_the_api() -> None:
    model = _mistral_model_class()(model_name="mistral-large-latest", api_key="test-key")
    result = model._create_chat_result(
        {
            "model": "mistral-large-2411",
            "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )
    assert result.llm_output["model_name"] == "mistral-large-2411"
