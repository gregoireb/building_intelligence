"""RAG quality test cases for expected route and response behavior.

Not integration tests: agent outputs and fallback are mocked so cases stay
deterministic and fast without requiring a live LLM API.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from backend.db.database import create_project, get_connection, init_db
from backend.rag.chain import run_chat_graph


@pytest.fixture()
def connection(tmp_path: Path):
    db_path = tmp_path / "chain_quality.sqlite3"
    conn = get_connection(db_path=db_path)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


class _FakeAgent:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = messages

    def invoke(self, _payload, _config=None):
        return {"messages": self._messages}


CASES: list[dict[str, Any]] = [
    {
        "question": "What is the embodied carbon of the building?",
        "expected_route": "carbon_summary",
        "must_contain": ["kgco2e", "concrete"],
        "messages": [
            ToolMessage(
                content=json.dumps(
                    {
                        "sources": [
                            {"type": "carbon_report", "material": "concrete"},
                        ]
                    }
                ),
                name="carbon_summary",
                tool_call_id="t1",
            ),
            AIMessage(content="Embodied carbon is led by concrete at 1228.80 kgCO2e."),
        ],
    },
    {
        "question": "Which defects were observed on the 2nd floor?",
        "expected_route": "vector_search",
        "must_contain": ["floor", "defect"],
        "messages": [
            ToolMessage(
                content=json.dumps(
                    {
                        "sources": [
                            {
                                "type": "chunk",
                                "id": 5,
                                "source_type": "pdf",
                                "text": "Level 2 facade has vertical cracks.",
                                "metadata": {"page": 1},
                                "distance": 0.4,
                            }
                        ]
                    }
                ),
                name="vector_search",
                tool_call_id="t1",
            ),
            AIMessage(content="A defect on floor 2 is vertical cracking on the facade."),
        ],
    },
    {
        "question": "What is the total floor area and embodied carbon?",
        "expected_route": "multi_tool",
        "must_contain": ["m2", "kgco2e"],
        "messages": [
            ToolMessage(
                content=json.dumps({"sources": [{"type": "sql_metrics", "project_id": 1}]}),
                name="sql_query",
                tool_call_id="t1",
            ),
            ToolMessage(
                content=json.dumps({"sources": [{"type": "carbon_report", "material": "steel"}]}),
                name="carbon_summary",
                tool_call_id="t2",
            ),
            AIMessage(content="Total floor area is 60 m2 and embodied carbon is 56076.75 kgCO2e."),
        ],
    },
    {
        "question": "Tell me about the Eiffel Tower",
        "expected_route": "grounded_fallback",
        "must_contain": ["not mentioned"],
        "messages": [
            AIMessage(content="I'll inspect available project data."),
        ],
        "fallback_output": {
            "route": "grounded_fallback",
            "response": "The Eiffel Tower is not mentioned in this project data.",
            "sources": [],
        },
    },
]


@pytest.mark.parametrize("case", CASES, ids=[case["question"][:40] for case in CASES])
def test_routing_and_content(case: dict[str, Any], monkeypatch, connection) -> None:
    project_id = create_project(connection, name="Quality Suite")

    monkeypatch.setattr(
        "backend.rag.chain.create_react_agent",
        lambda *_args, **_kwargs: _FakeAgent(case["messages"]),
    )

    fallback_output = case.get("fallback_output")
    if fallback_output is not None:
        monkeypatch.setattr(
            "backend.rag.chain._build_grounded_fallback_answer",
            lambda *_args, **_kwargs: fallback_output,
        )

    result = run_chat_graph(connection, project_id, case["question"])
    assert result["route"] == case["expected_route"]

    answer = str(result.get("response", "")).lower()
    for needle in case["must_contain"]:
        assert needle in answer
