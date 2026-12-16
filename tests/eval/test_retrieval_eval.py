"""End-to-end retrieval evaluation on the seed dataset (needs PostgreSQL, no LLM).

Runs with the test embedding model (all-MiniLM-L6-v2 by default, weak on FR/DE/NL), so the
floors below are regression guards for the harness and pipeline, not quality targets.
Skipped automatically when PostgreSQL is unreachable; deselect with `-m "not eval"`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core.config import settings
from backend.eval.dataset import load_dataset
from backend.eval.report import build_report, render_markdown, write_report
from backend.eval.runner import run_evaluation

pytestmark = pytest.mark.eval


def test_retrieval_eval_on_seed_dataset(connection, tmp_path: Path) -> None:
    dataset, corpus = load_dataset(settings.EVAL_DATASET_PATH)

    result = run_evaluation(connection, corpus, dataset.questions, tmp_path / "corpus", k=5)

    assert result["answers"] is None
    assert result["config"]["n_chunks"] >= len(corpus.documents)
    summary = result["retrieval"]["summary"]
    answerable = [item for item in dataset.questions if not item.unanswerable]
    assert summary["overall"]["n"] == len(answerable)
    assert set(summary["by_language"]) == {"fr", "de", "nl", "en"}
    # Regression floors measured with all-MiniLM-L6-v2 (baseline recall@5 = 0.82, MRR@5 = 0.68).
    assert summary["overall"]["recall@5"] >= 0.6
    assert summary["overall"]["mrr@5"] >= 0.45
    for record in result["retrieval"]["questions"]:
        assert len(record["retrieved"]) == 5

    report = build_report(settings.EVAL_DATASET_PATH, [result])
    json_path, md_path = write_report(report, tmp_path / "out", "seed")
    assert json_path.exists() and md_path.exists()
    assert "recall@5" in render_markdown(report)
