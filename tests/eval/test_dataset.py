"""Seed dataset / corpus integrity checks (no database, no LLM)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.core.config import settings
from backend.eval.corpus import render_corpus
from backend.eval.dataset import SUPPORTED_LANGUAGES, QAItem, load_dataset, validate_dataset
from backend.eval.text import normalize_text
from backend.pipeline.connectors.pdf_connector import PDFConnector


@pytest.fixture(scope="module")
def seed():
    return load_dataset(settings.EVAL_DATASET_PATH)


def test_seed_dataset_is_consistent_with_corpus(seed) -> None:
    dataset, corpus = seed
    assert validate_dataset(dataset, corpus) == []


def test_seed_dataset_covers_languages_and_abstention(seed) -> None:
    dataset, _ = seed
    assert 12 <= len(dataset.questions) <= 30
    assert {item.language for item in dataset.questions} == set(SUPPORTED_LANGUAGES)
    for language in SUPPORTED_LANGUAGES:
        in_language = [item for item in dataset.questions if item.language == language]
        assert any(item.unanswerable for item in in_language), language
        assert any(not item.unanswerable for item in in_language), language
    assert any(item.cross_lingual for item in dataset.questions)


def test_expected_quotes_survive_pdf_rendering_and_extraction(seed, tmp_path: Path) -> None:
    """Quotes must be findable in what the production PDFConnector extracts, per page."""
    dataset, corpus = seed
    pages_by_doc: dict[str, dict[int, str]] = {}
    for doc_id, path in render_corpus(corpus, tmp_path).items():
        raw = PDFConnector(path).extract()
        pages_by_doc[doc_id] = {page["page"]: normalize_text(page["text"]) for page in raw["pages"]}
        assert not any(page["ocr_fallback"] for page in raw["pages"]), doc_id

    for item in dataset.questions:
        for passage in item.expected_passages:
            assert normalize_text(passage.quote) in pages_by_doc[passage.doc][passage.page], item.id


def test_unanswerable_items_cannot_carry_expected_passages() -> None:
    with pytest.raises(ValidationError):
        QAItem.model_validate(
            {
                "id": "x",
                "language": "en",
                "question": "Is there asbestos?",
                "unanswerable": True,
                "answer_facts": [["no"]],
            }
        )


def test_validate_dataset_reports_missing_quote(seed) -> None:
    dataset, corpus = seed
    broken = dataset.model_copy(deep=True)
    broken.questions[0].expected_passages[0].quote = "This sentence is not in the corpus."
    errors = validate_dataset(broken, corpus)
    assert len(errors) == 1 and "quote not found" in errors[0]
