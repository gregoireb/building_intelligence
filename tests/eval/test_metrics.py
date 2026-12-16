"""Unit tests for pure evaluation metrics."""

from __future__ import annotations

import pytest

from backend.eval.dataset import ExpectedPassage, QAItem
from backend.eval.metrics import (
    RetrievedChunk,
    citation_scores,
    fact_coverage,
    fact_present,
    hit_at_k,
    looks_like_abstention,
    quote_coverage,
    recall_at_k,
    reciprocal_rank,
    relevance_matrix,
)
from backend.eval.runner import score_answer, summarize_answers

PASSAGES = [
    ExpectedPassage(doc="a", page=1, quote="The crack width is 0.4 mm on the south facade."),
    ExpectedPassage(doc="a", page=2, quote="Estimated repair cost: 85 000 EUR."),
]
CHUNKS = [
    RetrievedChunk(1, "b", 1, "The crack width is 0.4 mm on the south facade."),  # wrong doc
    RetrievedChunk(2, "a", 2, "Intro. Estimated repair cost: 85 000 EUR. End."),
    RetrievedChunk(3, "a", 1, "Header. The crack width is 0.4 mm on the"),  # quote split by chunking
    RetrievedChunk(4, "a", 1, "Unrelated text about roofs."),
]


def test_quote_coverage_handles_exact_partial_and_whitespace() -> None:
    assert quote_coverage("Crack  width\nis 0.4 mm", "the crack width is 0.4 mm here") == 1.0
    assert 0.6 < quote_coverage(PASSAGES[0].quote, CHUNKS[2].text) < 1.0
    assert quote_coverage(PASSAGES[0].quote, CHUNKS[3].text) < 0.3


def test_ranking_metrics() -> None:
    matrix = relevance_matrix(CHUNKS, PASSAGES, threshold=0.6)
    assert matrix == [[False, False], [False, True], [True, False], [False, False]]
    assert recall_at_k(matrix, 2, 1) == 0.0
    assert recall_at_k(matrix, 2, 2) == 0.5
    assert recall_at_k(matrix, 2, 3) == 1.0
    assert hit_at_k(matrix, 1) == 0.0 and hit_at_k(matrix, 2) == 1.0
    assert reciprocal_rank(matrix, 5) == 0.5
    assert reciprocal_rank(matrix, 1) == 0.0


@pytest.mark.parametrize(
    ("answer", "variants", "expected"),
    [
        ("L'ouverture maximale est de 0,4 mm.", ["0,4 mm", "0.4 mm"], True),
        ("Width: 0.4 mm", ["0,4 mm", "0.4 mm"], True),
        ("Width: 10.4 mm", ["0.4 mm"], False),
        ("The cracks reach 13 mm.", ["3 mm"], False),
        ("Des EPAUFRURES sont visibles", ["épaufrures"], True),
        ("Kosten: 240.000 EUR", ["240 000", "240.000"], True),
    ],
)
def test_fact_present(answer: str, variants: list[str], expected: bool) -> None:
    assert fact_present(answer, variants) is expected


def test_fact_coverage_counts_each_fact_once() -> None:
    coverage, flags = fact_coverage("Fire doors must be repaired immediately.", [["fire door", "fire doors"], ["12 mm"]])
    assert coverage == 0.5 and flags == [True, False]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("The documents do not mention a sprinkler inspection.", True),
        ("Le rapport ne mentionne pas la classe énergétique.", True),
        ("Im Bericht sind keine Angaben zur Aufzugsanlage enthalten.", True),
        ("Er wordt geen informatie gegeven over asbest.", True),
        ("", True),
        ("The maximum deformation is 12 mm.", False),
    ],
)
def test_abstention_heuristic(answer: str, expected: bool) -> None:
    assert looks_like_abstention(answer) is expected


def test_citation_scores() -> None:
    index = {chunk.chunk_id: chunk for chunk in CHUNKS}
    scores = citation_scores([2, 4, 2, 99], index, PASSAGES, retrieved_ids=[2, 3], threshold=0.6)
    assert scores["n_citations"] == 2  # duplicates and unknown ids ignored
    assert scores["citation_precision"] == 0.5
    assert scores["citation_recall"] == 0.5
    assert scores["cited_in_retrieved"] == 0.5


def test_score_answer_and_summary_for_answerable_and_unanswerable() -> None:
    index = {chunk.chunk_id: chunk for chunk in CHUNKS}
    answerable = QAItem(
        id="q1", language="en", question="What is the crack width?", expected_passages=[PASSAGES[0]],
        answer_facts=[["0.4 mm"]],
    )
    unanswerable = QAItem(id="q2", language="en", question="Is there asbestos?", unanswerable=True)

    good = score_answer(
        answerable,
        {"response": "The crack width is 0.4 mm.", "sources": [{"type": "chunk", "id": 3}], "route": "vector_search"},
        index, [3], 0.6,
    )
    hallucinated = score_answer(
        unanswerable,
        {"response": "Yes, asbestos was found.", "sources": [{"type": "chunk", "id": 4}], "route": "vector_search"},
        index, [3], 0.6,
    )
    assert good["fact_coverage"] == 1.0 and good["citation_precision"] == 1.0 and good["abstention_correct"]
    assert not hallucinated["abstained"] and not hallucinated["abstention_correct"]

    summary = summarize_answers([good, hallucinated])
    assert summary["abstention_accuracy"] == 0.5
    assert summary["missed_abstention_rate"] == 1.0
    assert summary["false_abstention_rate"] == 0.0
    assert summary["abstention_source"] == "heuristic"


def test_judge_parses_text_blocks_and_ignores_thinking() -> None:
    from backend.eval.judge import _extract_json, _reply_text

    content = [
        {"type": "thinking", "thinking": [{"type": "text", "text": '{"abstained": true} draft'}]},
        {"type": "text", "text": 'Verdict:\n{"abstained": false, "facts_supported": [true]}'},
    ]
    assert _extract_json(_reply_text(content)) == {"abstained": False, "facts_supported": [True]}
