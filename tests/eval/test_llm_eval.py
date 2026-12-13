"""Answer evaluation against a live LLM (opt-in: costs API calls).

Skipped unless RUN_LLM_EVAL=1 and a real provider key is configured, e.g.:

    RUN_LLM_EVAL=1 PYTHONPATH=. backend/.venv/bin/python -m pytest tests/eval -m llm_eval
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from backend.core.config import settings
from backend.eval.dataset import load_dataset
from backend.eval.runner import run_evaluation

pytestmark = [pytest.mark.eval, pytest.mark.llm_eval]

# A few questions keep the opt-in run cheap: one answerable per language family + abstentions.
SMOKE_QUESTION_IDS = ["fr-01", "en-02", "de-04", "nl-04"]


def _llm_available() -> bool:
    key = settings.MISTRAL_API_KEY if settings.LLM_PROVIDER == "mistral" else settings.ANTHROPIC_API_KEY
    return bool(key.strip()) and key != "test-key"


@pytest.mark.skipif(os.getenv("RUN_LLM_EVAL") != "1", reason="set RUN_LLM_EVAL=1 to call the LLM API")
def test_llm_answer_eval_smoke(connection, tmp_path: Path) -> None:
    if not _llm_available():
        pytest.skip("No LLM API key configured.")
    dataset, corpus = load_dataset(settings.EVAL_DATASET_PATH)
    items = dataset.select(ids=SMOKE_QUESTION_IDS)

    result = run_evaluation(connection, corpus, items, tmp_path, k=5, with_llm=True, judge=True)

    summary = result["answers"]["summary"]
    assert summary["n"] == len(items)
    assert summary["n_errors"] == 0
    assert summary["abstention_source"] == "judge"
    for record in result["answers"]["questions"]:
        assert record["answer"]
