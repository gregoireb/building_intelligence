"""Unit tests for LangGraph ReAct tool-calling chain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from backend.db.database import create_carbon_report, create_chunk, create_project, get_connection, init_db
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
    monkeypatch.setattr("backend.rag.chain.create_react_agent", lambda *_args, **_kwargs: _FakeAgent(messages))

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
    monkeypatch.setattr("backend.rag.chain.create_react_agent", lambda *_args, **_kwargs: _FakeAgent(messages))

    result = run_chat_graph(connection, project_id, "What are cracks on level 2 and carbon footprint?")
    assert result["route"] == "multi_tool"
    assert len(result["sources"]) == 2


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
