"""Answer policy through POST /api/v1/projects/{id}/chat with a fake agent and fake LLM.

The real chain runs (guard, grounded fallback, vector search on the test database); only the
LangGraph agent and the chat model are replaced. Covers abstain, partial and supported answers,
their storage in the history and the provenance bundle.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from backend.db.database import create_chunk, get_db_connection
from backend.db.tenancy import tenant_tx
from backend.rag import chain as chain_module
from backend.rag.prompts import NO_PROJECT_DATA_REPLY

CHUNK_TEXT = "Vertical crack of 0.4 mm on the level 2 facade."


class _FakeAgent:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = messages

    def invoke(self, _payload, _config=None):  # noqa: ANN001, ANN202
        return {"messages": self._messages}


class _FakeModel:
    """Chat model of the grounded fallback; counts its calls."""

    calls = 0

    def invoke(self, _messages):  # noqa: ANN001, ANN202
        _FakeModel.calls += 1
        return AIMessage(content="invented answer")


def _agent_says(monkeypatch, messages: list[Any]) -> None:  # noqa: ANN001
    monkeypatch.setattr(chain_module, "create_react_agent", lambda *_a, **_k: _FakeAgent(messages))


def _vector_result(chunk_id: int) -> ToolMessage:
    payload = {
        "results": [{"id": chunk_id, "text": CHUNK_TEXT, "metadata": {"page": 3}, "distance": 0.2}],
        "sources": [{"type": "chunk", "id": chunk_id}],
    }
    return ToolMessage(content=json.dumps(payload), name="vector_search", tool_call_id="t1")


def _ask(client: TestClient, project_id: int, question: str) -> dict:
    resp = client.post(f"/api/v1/projects/{project_id}/chat", json={"question": question})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_chat_abstains_partially_supports_and_supports(monkeypatch, database_url: str, default_tenant) -> None:
    _FakeModel.calls = 0
    monkeypatch.setattr(chain_module, "get_chat_model", lambda: _FakeModel())
    from backend.main import app

    with TestClient(app) as client:
        project_id = int(client.post("/api/v1/projects", json={"name": "Policy"}).json()["id"])

        # 1. Empty project: the agent's text is discarded, the fallback finds nothing and abstains
        #    without calling the LLM for an answer.
        _agent_says(monkeypatch, [AIMessage(content="The roof was replaced in 2019.")])
        abstained = _ask(client, project_id, "When was the roof replaced?")
        assert abstained["answer"] == NO_PROJECT_DATA_REPLY
        assert abstained["sources"] == []
        assert abstained["support"]["status"] == "unsupported" and abstained["support"]["abstained"] is True
        assert abstained["support"]["reason"] == "no_retrieved_chunks"
        assert abstained["provenance"]["ai_generated"] is False
        assert abstained["provenance"]["answer_support"] == abstained["support"]
        assert _FakeModel.calls == 0

        conn = get_db_connection()
        try:
            with tenant_tx(conn, default_tenant):
                chunk_id = create_chunk(conn, project_id, None, "pdf", CHUNK_TEXT, metadata={"page": 3})
        finally:
            conn.close()

        # 2. Uncited answer with a number found in no source: partially supported.
        _agent_says(monkeypatch, [_vector_result(chunk_id), AIMessage(content="A crack of 0.9 mm was seen.")])
        partial = _ask(client, project_id, "Any cracks?")
        assert partial["support"]["status"] == "partially_supported"
        assert partial["support"]["reason"] == "no_citation"
        numbers = next(c for c in partial["support"]["checks"] if c["name"] == "numbers_in_sources")
        assert numbers["unverified_numbers"] == ["0.9"]

        # 3. Cited answer whose number is in the cited chunk: supported.
        _agent_says(monkeypatch, [_vector_result(chunk_id), AIMessage(content=f"A 0.4 mm crack on level 2 [chunk {chunk_id}].")])
        supported = _ask(client, project_id, "Any cracks?")
        assert supported["support"]["status"] == "supported"
        assert supported["support"]["source_count"] == 1
        assert supported["support"]["cited_chunk_ids"] == [chunk_id]

        # Statuses are stored with the messages and returned by the history.
        history = client.get(f"/api/v1/projects/{project_id}/chat").json()
        replies = [m for m in history if m["role"] == "assistant"]
        assert [m["support"]["status"] for m in replies] == ["unsupported", "partially_supported", "supported"]
        assert all(m["support"] is None for m in history if m["role"] == "user")

        # The provenance bundle carries the status and the checks performed.
        bundle = client.get(f"/api/v1/projects/{project_id}/chat/{replies[-1]['id']}/provenance").json()
        assert bundle["bundle_metadata"]["format_version"] == 2
        assert bundle["answer"]["support"]["status"] == "supported"
        assert {c["name"] for c in bundle["answer"]["provenance"]["answer_support"]["checks"]} >= {
            "retrieval_gate", "citations_present", "citations_retrieved", "numbers_in_sources"
        }
        zipped = client.get(
            f"/api/v1/projects/{project_id}/chat/{replies[0]['id']}/provenance", params={"format": "zip"}
        )
        readme = zipfile.ZipFile(io.BytesIO(zipped.content)).read("README.txt").decode()
        assert "Answer support: unsupported (abstained" in readme
