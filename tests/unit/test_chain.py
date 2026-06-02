"""Unit tests for the LangChain agent-backed tool-calling chain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.database import create_carbon_report, create_chunk, create_project, get_connection, init_db
from backend.db.database import upsert_chunk_embedding
from backend.rag.chain import run_chat_graph


@pytest.fixture()
def connection(tmp_path: Path):
    db_path = tmp_path / "chain.sqlite3"
    conn = get_connection(db_path=db_path)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


class _FakeAgent:
    def __init__(self, messages):
        self._messages = messages

    def invoke(self, _payload, _config=None):
        return {"messages": self._messages}


def test_chain_single_tool_route(monkeypatch, connection) -> None:
    """When one tool is used, route should equal that tool name."""
    project_id = create_project(connection, name="Chain SQL")
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="ifc",
        text="IfcWall summary",
        metadata={"volume_m3": 12.0},
    )

    messages = [
        ToolMessage(content=json.dumps({"sources": [{"type": "sql_summary", "project_id": project_id}]}), name="sql_query", tool_call_id="t1"),
        AIMessage(content="There are structured metrics available."),
    ]
    monkeypatch.setattr("backend.rag.chain.create_agent", lambda *_args, **_kwargs: _FakeAgent(messages))

    result = run_chat_graph(connection, project_id, "How many records are there?")
    assert result["route"] == "sql_query"
    assert result["sources"]


def test_chain_multi_tool_route(monkeypatch, connection) -> None:
    """When multiple tools are used, route should be multi_tool and merge sources."""
    project_id = create_project(connection, name="Chain Multi")
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="pdf",
        text="Crack observed on level 2.",
        metadata={"page": 2},
    )
    create_carbon_report(
        connection,
        project_id=project_id,
        file_id=None,
        material="steel",
        volume_m3=2.0,
        carbon_kgco2e=15700.0,
        factor_source="ICE v3",
    )

    messages = [
        ToolMessage(content=json.dumps({"sources": [{"type": "chunk", "id": 1}]}), name="vector_search", tool_call_id="t1"),
        ToolMessage(content=json.dumps({"sources": [{"type": "carbon_report", "material": "steel"}]}), name="carbon_summary", tool_call_id="t2"),
        AIMessage(content="Level 2 has cracks and steel drives carbon impact."),
    ]
    monkeypatch.setattr("backend.rag.chain.create_agent", lambda *_args, **_kwargs: _FakeAgent(messages))

    result = run_chat_graph(connection, project_id, "What are cracks on level 2 and carbon footprint?")
    assert result["route"] == "multi_tool"
    assert len(result["sources"]) == 2


def test_chain_retries_when_first_pass_skips_tools(monkeypatch, connection) -> None:
    """If first pass skips tool calls, chain should retry with forced tool usage."""
    project_id = create_project(connection, name="Chain Retry")
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="pdf",
        text="Vertical crack on level 2 facade.",
        metadata={"page": 1},
    )

    first_pass = _FakeAgent([AIMessage(content="I'll inspect the project and answer shortly.")])
    second_pass = _FakeAgent(
        [
            ToolMessage(
                content=json.dumps(
                    {
                        "sources": [
                            {
                                "type": "chunk",
                                "id": 1,
                                "source_type": "pdf",
                                "text": "Vertical crack on level 2 facade.",
                                "metadata": {"page": 1},
                                "distance": 0.3,
                            }
                        ]
                    }
                ),
                name="vector_search",
                tool_call_id="t1",
            ),
            AIMessage(content="A vertical crack was observed on level 2 facade."),
        ]
    )
    agents = [first_pass, second_pass]

    def _fake_create_agent(*_args, **_kwargs):
        return agents.pop(0)

    monkeypatch.setattr("backend.rag.chain.create_agent", _fake_create_agent)

    result = run_chat_graph(connection, project_id, "Which defects were observed?")
    assert result["route"] == "vector_search"
    assert result["sources"]
    assert not agents


def test_chain_falls_back_when_provider_tool_call_fails(monkeypatch, connection) -> None:
    """Provider-side tool call failures should degrade to grounded fallback instead of crashing."""
    project_id = create_project(connection, name="Tool Failure")
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="api",
        text="Coordinates: 49.604090295, 6.133074868.",
        metadata={"coordinates": [6.133074868, 49.604090295]},
    )

    def _raise_tool_failure(*_args, **_kwargs):
        raise RuntimeError(
            "tool_use_failed: Failed to call a function. invalid_request_error"
        )

    fallback_result = {
        "route": "grounded_fallback",
        "response": "The project coordinates are 49.604090295, 6.133074868.",
        "sources": [{"type": "chunk", "id": 1, "source_type": "api", "text": "Coordinates"}],
    }

    from backend.rag import chain as chain_module

    monkeypatch.setattr("backend.rag.chain.create_agent", _raise_tool_failure)
    monkeypatch.setattr(chain_module, "_build_grounded_fallback_answer", lambda *_args, **_kwargs: fallback_result)

    result = run_chat_graph(connection, project_id, "What are the coordinates?")
    assert result == fallback_result


def test_sql_query_tool_returns_real_metrics(connection) -> None:
    """sql_query tool should return useful quantities (area/volume/year), not only chunk counts."""
    project_id = create_project(connection, name="Metrics", address="Luxembourg")
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="ifc",
        text="Element",
        metadata={"area_m2": 30.0, "volume_m3": 10.0, "year_built": 1978},
    )
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="api",
        text="Geoportail",
        metadata={"surface_m2": 120.0},
    )

    from backend.rag import chain as chain_module

    chain_module._get_model.cache_clear()
    tools = chain_module._build_tools(connection, project_id)
    sql_tool = next(tool for tool in tools if tool.name == "sql_query")
    payload = json.loads(sql_tool.invoke({"project_id": project_id, "query": "total floor area"}))
    metrics = payload["metrics"]
    assert metrics["total_floor_area_m2"] >= 150.0
    assert metrics["total_volume_m3"] == 10.0
    assert metrics["year_built_min"] == 1978
    assert metrics["geoportail_surface_m2"] == 120.0


def test_retrieve_project_chunks_falls_back_without_embeddings(connection, monkeypatch) -> None:
    """Chunk retrieval should avoid embedding queries when a project has no stored vectors."""
    project_id = create_project(connection, name="API Only", address="Luxembourg")
    create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="api",
        text="Building at 12, Avenue de la Gare 1610 Luxembourg; coordinates: 49.604090295, 6.133074868.",
        metadata={"coordinates": [6.133074868, 49.604090295]},
    )

    from backend.rag import chain as chain_module

    monkeypatch.setattr(
        "backend.rag.chain.embed_text",
        lambda _query: (_ for _ in ()).throw(AssertionError("embed_text should not be called without embeddings")),
    )

    rows = chain_module._retrieve_project_chunks_for_question(connection, project_id, "quelles sont les coordonnees ?")
    assert rows
    assert "Avenue de la Gare" in str(rows[0]["text"])


def test_vector_search_tool_sources_include_distance(connection, monkeypatch) -> None:
    """vector_search should carry per-source distance in the tool `sources` payload."""
    project_id = create_project(connection, name="Vector Sources")
    chunk_id = create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="pdf",
        text="Crack observed near the north facade.",
        metadata={"page": 4},
    )
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    embedding = [0.01] * embedding_dim
    upsert_chunk_embedding(connection, chunk_id, embedding)
    monkeypatch.setattr("backend.rag.chain.embed_text", lambda _query: embedding)

    from backend.rag import chain as chain_module

    tools = chain_module._build_tools(connection, project_id)
    vector_tool = next(tool for tool in tools if tool.name == "vector_search")
    payload = json.loads(vector_tool.invoke({"project_id": project_id, "query": "facade crack"}))

    assert payload["sources"]
    source = payload["sources"][0]
    assert source["id"] == chunk_id
    assert source["source_type"] == "pdf"
    assert source["metadata"]["page"] == 4
    assert isinstance(source["distance"], float)


def test_grounded_fallback_sources_include_distance(connection, monkeypatch) -> None:
    """grounded_fallback should include rich source payload with distance when available."""
    project_id = create_project(connection, name="Fallback Sources")
    chunk_id = create_chunk(
        connection,
        project_id=project_id,
        file_id=None,
        source_type="pdf",
        text="Observed crack on slab edge.",
        metadata={"page": 3},
    )
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    embedding = [0.02] * embedding_dim
    upsert_chunk_embedding(connection, chunk_id, embedding)

    from backend.rag import chain as chain_module

    monkeypatch.setattr("backend.rag.chain.embed_text", lambda _query: embedding)

    class _FakeModel:
        def invoke(self, _messages):
            class _Result:
                content = "Grounded answer"

            return _Result()

    monkeypatch.setattr(chain_module, "_get_model", lambda: _FakeModel())

    result = chain_module._build_grounded_fallback_answer(connection, project_id, "Where are cracks?")
    assert result["route"] == "grounded_fallback"
    assert result["sources"]
    source = result["sources"][0]
    assert source["id"] == chunk_id
    assert source["source_type"] == "pdf"
    assert source["text"] == "Observed crack on slab edge."
    assert source["metadata"]["page"] == 3
    assert isinstance(source["distance"], float)


def test_strip_generic_leadin_removes_repetitive_prefixes() -> None:
    from backend.rag import chain as chain_module

    stripped = chain_module._strip_generic_leadin(
        "Based on the provided context, cracks were found on level 2."
    )
    assert stripped == "cracks were found on level 2."

    stripped_alt = chain_module._strip_generic_leadin(
        "From the context: steel bars show corrosion signs."
    )
    assert stripped_alt == "steel bars show corrosion signs."
