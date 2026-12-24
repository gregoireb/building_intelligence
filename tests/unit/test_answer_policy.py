"""Unit tests of the abstain-when-unsupported answer policy (backend/rag/answer_policy.py).

Pure rules first (no database), then the chain integration with a mocked agent, retrieval and LLM.
"""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from backend.core.config import settings
from backend.db.database import create_project
from backend.rag import chain as chain_module
from backend.rag.answer_policy import (
    Evidence,
    check_citations,
    collect_agent_evidence,
    evaluate_answer,
    parse_support_verdict,
    retrieval_gate,
    rows_evidence,
    tool_returned_data,
    unverified_numbers,
)
from backend.rag.prompts import (
    EMPTY_COMPLETION_REPLY,
    LOW_RELEVANCE_REPLY,
    NO_PROJECT_DATA_REPLY,
    SUPPORT_CHECK_PROMPT_VERSION,
)
from backend.rag.chain import run_chat_graph

MAX = 0.8


def _vector(results: list[dict]) -> ToolMessage:
    sources = [{"type": "chunk", "id": r["id"]} for r in results]
    return ToolMessage(content=json.dumps({"results": results, "sources": sources}), name="vector_search", tool_call_id="v")


def _chunks(*items: tuple[int, str, float | None]) -> Evidence:
    return rows_evidence([{"id": i, "text": t, "distance": d} for i, t, d in items])


# --------------------------------------------------------------------------- retrieval gate


def test_gate_fails_without_any_retrieved_chunk_or_tool_data() -> None:
    gate = retrieval_gate(Evidence(), MAX)
    assert gate["passed"] is False and gate["reason"] == "no_retrieved_chunks"


def test_gate_fails_when_every_chunk_is_beyond_the_distance_threshold() -> None:
    gate = retrieval_gate(_chunks((1, "a", 0.9), (2, "b", 0.95)), MAX)
    assert gate["passed"] is False and gate["reason"] == "low_relevance"
    assert gate["best_distance"] == 0.9 and gate["max_distance"] == MAX


def test_gate_passes_with_one_close_chunk_or_an_unknown_distance() -> None:
    assert retrieval_gate(_chunks((1, "a", 0.9), (2, "b", 0.3)), MAX)["passed"] is True
    assert retrieval_gate(_chunks((1, "a", None)), MAX)["passed"] is True


def test_gate_passes_on_structured_tool_data_alone() -> None:
    evidence = collect_agent_evidence(
        [ToolMessage(content=json.dumps({"summary": [{"material": "steel", "total_carbon_kgco2e": 10.0}],
                                         "sources": [{"type": "carbon_report", "material": "steel"}]}),
                     name="carbon_summary", tool_call_id="c")]
    )
    gate = retrieval_gate(evidence, MAX)
    assert gate["passed"] is True and gate["structured_tools_with_data"] == ["carbon_summary"]


def test_empty_structured_results_are_not_data() -> None:
    assert tool_returned_data("carbon_summary", {"summary": [], "sources": []}) is False
    assert tool_returned_data("sql_query", {"metrics": {"total_volume_m3": 0.0, "project_address": None},
                                            "sources": [{"type": "sql_metrics"}]}) is False
    assert tool_returned_data("sql_query", {"metrics": {"total_volume_m3": 12.0}, "sources": []}) is True


# --------------------------------------------------------------------------- citations


def test_citations_of_retrieved_chunks_are_kept() -> None:
    answer, cited, stripped = check_citations("Crack on level 2 [chunk 5]. Rust [chunk 7 | Eurocodes].", [5, 7])
    assert answer == "Crack on level 2 [chunk 5]. Rust [chunk 7 | Eurocodes]."
    assert cited == [5, 7] and stripped == []


def test_citations_of_chunks_not_retrieved_are_stripped_and_flagged() -> None:
    answer, cited, stripped = check_citations("Crack [chunk 5]. Rust [chunk 99]. Both [chunk 5, chunk 42].", [5])
    assert answer == "Crack [chunk 5]. Rust. Both [chunk 5]."
    assert cited == [5] and stripped == [99, 42]


def test_other_brackets_are_not_citations() -> None:
    answer, cited, stripped = check_citations("See [note] and [1].", [1])
    assert answer == "See [note] and [1]." and cited == [] and stripped == []


# --------------------------------------------------------------------------- numbers


@pytest.mark.parametrize(
    ("answer", "sources", "expected"),
    [
        ("Width 0.3 mm.", ["max width 0.3 mm"], []),
        ("Width 0,3 mm.", ["max width 0.3 mm"], []),
        ("About 1229 kgCO2e.", ["1228.8 kgCO2e"], []),  # rounding of the source value
        ("1,228.80 kgCO2e", ["1228.8"], []),
        ("Built in 1975, area 450 m2.", ["built in 1975"], ["450"]),
        ("3 cracks on level 2.", ["cracks"], []),  # integers 0-9 are ignored
        ("Width 0.5 mm.", ["max width 0.3 mm"], ["0.5"]),
    ],
)
def test_numbers_must_appear_in_a_source(answer: str, sources: list[str], expected: list[str]) -> None:
    assert unverified_numbers(answer, "question?", sources) == expected


def test_numbers_from_the_question_are_not_flagged() -> None:
    assert unverified_numbers("Yes, the slab at 450 m2 is cracked.", "Is the 450 m2 slab cracked?", ["cracked"]) == []


# --------------------------------------------------------------------------- status


def test_cited_and_verified_answer_is_supported() -> None:
    _, support = evaluate_answer("Width is 0.3 mm [chunk 1].", "Width?", _chunks((1, "Width 0.3 mm.", 0.2)), max_distance=MAX)
    assert support["status"] == "supported" and support["source_count"] == 1 and support["cited_chunk_ids"] == [1]
    assert {c["name"] for c in support["checks"]} >= {"retrieval_gate", "citations_present", "citations_retrieved", "numbers_in_sources"}


def test_uncited_answer_is_partially_supported() -> None:
    _, support = evaluate_answer("Width is 0.3 mm.", "Width?", _chunks((1, "Width 0.3 mm.", 0.2)), max_distance=MAX)
    assert support["status"] == "partially_supported" and support["reason"] == "no_citation"


def test_stripped_citation_downgrades_to_partial() -> None:
    answer, support = evaluate_answer("Width 0.3 mm [chunk 1] [chunk 9].", "Width?", _chunks((1, "0.3 mm", 0.2)), max_distance=MAX)
    assert "[chunk 9]" not in answer
    assert support["status"] == "partially_supported" and support["reason"] == "citations_retrieved"


def test_unverified_number_downgrades_to_partial_and_can_be_disabled() -> None:
    evidence = _chunks((1, "Width 0.3 mm.", 0.2))
    _, support = evaluate_answer("Width is 0.7 mm [chunk 1].", "Width?", evidence, max_distance=MAX)
    assert support["status"] == "partially_supported" and support["reason"] == "numbers_in_sources"
    _, support = evaluate_answer("Width is 0.7 mm [chunk 1].", "Width?", evidence, max_distance=MAX, number_check=False)
    assert support["status"] == "supported"


def test_tool_only_answer_with_data_is_supported() -> None:
    payload = {"summary": [{"material": "concrete", "total_carbon_kgco2e": 1228.8}],
               "sources": [{"type": "carbon_report", "material": "concrete"}]}
    evidence = collect_agent_evidence([ToolMessage(content=json.dumps(payload), name="carbon_summary", tool_call_id="c")])
    _, support = evaluate_answer("Concrete leads with 1228.80 kgCO2e.", "Carbon?", evidence, max_distance=MAX)
    assert support["status"] == "supported" and support["source_count"] == 1


def test_llm_verdict_parsing() -> None:
    assert parse_support_verdict("SUPPORTED") == "supported"
    assert parse_support_verdict("Partial.") == "partial"
    assert parse_support_verdict("unsupported, sorry") == "unsupported"
    assert parse_support_verdict("maybe") == "unparsed"


# --------------------------------------------------------------------------- chain integration


class _FakeAgent:
    def __init__(self, messages):  # noqa: ANN001
        self._messages = messages

    def invoke(self, _payload, _config=None):  # noqa: ANN001, ANN202
        return {"messages": self._messages}


class _CountingModel:
    def __init__(self, reply: str) -> None:
        self.reply, self.calls = reply, 0

    def invoke(self, _messages):  # noqa: ANN001, ANN202
        self.calls += 1
        return AIMessage(content=self.reply)


def _setup(monkeypatch, agent_messages, rows, model):  # noqa: ANN001, ANN202
    monkeypatch.setattr(chain_module, "create_react_agent", lambda *_a, **_k: _FakeAgent(agent_messages))
    monkeypatch.setattr(chain_module, "embed_text", lambda _q: [0.0])
    monkeypatch.setattr(chain_module, "_search_project_chunks", lambda *_a, **_k: (rows, True))
    monkeypatch.setattr(chain_module, "get_chat_model", lambda: model)


def test_chain_abstains_without_llm_when_nothing_is_retrieved(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Abstain empty")
    model = _CountingModel("invented")
    _setup(monkeypatch, [AIMessage(content="The roof is fine.")], [], model)

    result = run_chat_graph(tenant_connection, project_id, "Roof state?", default_tenant)

    assert result["response"] == NO_PROJECT_DATA_REPLY and result["sources"] == []
    assert model.calls == 0
    support = result["generation"]["answer_support"]
    assert support["status"] == "unsupported" and support["abstained"] is True
    assert support["reason"] == "no_retrieved_chunks"
    assert result["generation"]["reply_kind"] == "canned"


def test_chain_abstains_without_llm_on_low_relevance(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Abstain far")
    far = [{"id": 3, "text": "Parking lot lighting.", "metadata": {}, "distance": 0.95}]
    model = _CountingModel("invented")
    # The agent's own search only found the same far chunk: its text is discarded.
    _setup(monkeypatch, [_vector([far[0]]), AIMessage(content="The roof is fine.")], far, model)

    result = run_chat_graph(tenant_connection, project_id, "Roof state?", default_tenant)

    assert result["response"] == LOW_RELEVANCE_REPLY and model.calls == 0
    support = result["generation"]["answer_support"]
    assert support["status"] == "unsupported" and support["reason"] == "low_relevance"
    assert support["checks"][0]["best_distance"] == 0.95
    # What was looked at is still recorded in the trace (provenance bundle).
    assert [c["id"] for c in result["generation"]["retrieved_chunks"]] == [3]


def test_chain_marks_cited_agent_answer_supported(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Supported")
    hit = {"id": 5, "text": "Vertical crack 0.4 mm on level 2.", "metadata": {}, "distance": 0.2}
    _setup(monkeypatch, [_vector([hit]), AIMessage(content="A 0.4 mm crack on level 2 [chunk 5].")], [], _CountingModel("x"))

    result = run_chat_graph(tenant_connection, project_id, "Cracks?", default_tenant)

    assert result["generation"]["answer_support"]["status"] == "supported", result["generation"]["answer_support"]
    assert result["generation"]["answer_support"]["source_count"] == 1


def test_chain_strips_citations_of_chunks_not_retrieved(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="Stripped")
    hit = {"id": 5, "text": "Crack on level 2.", "metadata": {}, "distance": 0.2}
    agent = [_vector([hit]), AIMessage(content="Crack on level 2 [chunk 5] and rust [chunk 77].")]
    _setup(monkeypatch, agent, [], _CountingModel("x"))

    result = run_chat_graph(tenant_connection, project_id, "Defects?", default_tenant)

    assert "[chunk 77]" not in result["response"] and "[chunk 5]" in result["response"]
    support = result["generation"]["answer_support"]
    assert support["status"] == "partially_supported"
    stripped = next(c for c in support["checks"] if c["name"] == "citations_retrieved")
    assert stripped["stripped_chunk_ids"] == [77]


def test_fallback_answer_gets_a_status_and_empty_completion_abstains(
    monkeypatch, tenant_connection, default_tenant
) -> None:
    project_id = create_project(tenant_connection, name="Fallback status")
    rows = [{"id": 11, "text": "Moisture in basement.", "metadata": {}, "distance": 0.1}]
    _setup(monkeypatch, [AIMessage(content="")], rows, _CountingModel("Moisture in the basement [chunk 11]."))
    result = run_chat_graph(tenant_connection, project_id, "Moisture?", default_tenant)
    assert result["generation"]["answer_support"]["status"] == "supported", result["generation"]["answer_support"]

    monkeypatch.setattr(chain_module, "get_chat_model", lambda: _CountingModel(""))
    result = run_chat_graph(tenant_connection, project_id, "Moisture?", default_tenant)
    assert result["response"] == EMPTY_COMPLETION_REPLY
    assert result["generation"]["answer_support"]["reason"] == "empty_completion"


def test_optional_llm_check_is_advisory(monkeypatch, tenant_connection, default_tenant) -> None:
    project_id = create_project(tenant_connection, name="LLM check")
    hit = {"id": 5, "text": "Crack on level 2.", "metadata": {}, "distance": 0.2}
    model = _CountingModel("UNSUPPORTED")
    _setup(monkeypatch, [_vector([hit]), AIMessage(content="Crack on level 2 [chunk 5].")], [], model)
    monkeypatch.setattr(settings, "ANSWER_LLM_SUPPORT_CHECK", True)

    result = run_chat_graph(tenant_connection, project_id, "Cracks?", default_tenant)

    support = result["generation"]["answer_support"]
    assert model.calls == 1
    assert support["llm_check"]["verdict"] == "unsupported" and support["llm_check"]["advisory"] is True
    assert support["status"] == "supported"  # the advisory verdict never changes the status
    assert result["generation"]["prompts"][-1]["version"] == SUPPORT_CHECK_PROMPT_VERSION
