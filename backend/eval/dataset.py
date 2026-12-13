"""QA evaluation dataset and synthetic corpus schemas, loading and validation.

Two YAML files describe an evaluation suite (see `data/eval/` and `docs/eval.md`):

- the **corpus**: synthetic documents, page by page, rendered to PDFs before ingestion;
- the **dataset**: questions with expected supporting passages (doc + page + quote),
  expected answer facts, and an `unanswerable` flag for abstention cases.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from backend.eval.text import normalize_text

Language = Literal["fr", "de", "nl", "en"]
SUPPORTED_LANGUAGES: tuple[str, ...] = ("fr", "de", "nl", "en")


class CorpusDocument(BaseModel):
    """One synthetic document; each entry of `pages` becomes one PDF page."""

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    language: Language
    title: str
    pages: list[str] = Field(min_length=1)

    @property
    def filename(self) -> str:
        return f"{self.id}.pdf"


class Corpus(BaseModel):
    version: int = 1
    documents: list[CorpusDocument] = Field(min_length=1)

    def get(self, doc_id: str) -> CorpusDocument | None:
        return next((doc for doc in self.documents if doc.id == doc_id), None)


class ExpectedPassage(BaseModel):
    """Evidence that supports an answer: document id, 1-based page and verbatim quote."""

    doc: str
    page: int = Field(ge=1)
    quote: str = Field(min_length=8)


class QAItem(BaseModel):
    id: str
    language: Language
    question: str = Field(min_length=5)
    documents: list[str] = Field(default_factory=list)
    unanswerable: bool = False
    expected_passages: list[ExpectedPassage] = Field(default_factory=list)
    # Each fact is a list of accepted surface variants ("0,4 mm", "0.4 mm").
    answer_facts: list[list[str]] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    @field_validator("answer_facts", mode="before")
    @classmethod
    def _wrap_single_variants(cls, value: object) -> object:
        """Allow a fact to be written as a plain string instead of a one-item list."""
        if isinstance(value, list):
            return [[item] if isinstance(item, str) else item for item in value]
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> QAItem:
        if self.unanswerable and (self.expected_passages or self.answer_facts):
            msg = f"{self.id}: unanswerable questions must not define passages or facts."
            raise ValueError(msg)
        if not self.unanswerable and not self.expected_passages:
            msg = f"{self.id}: answerable questions need at least one expected passage."
            raise ValueError(msg)
        if not self.unanswerable and not self.answer_facts:
            msg = f"{self.id}: answerable questions need at least one answer fact."
            raise ValueError(msg)
        return self

    @property
    def cross_lingual(self) -> bool:
        return "cross_lingual" in self.tags


class QADataset(BaseModel):
    version: int = 1
    corpus: str = "corpus.yaml"
    questions: list[QAItem] = Field(min_length=1)

    def select(self, ids: list[str] | None = None, limit: int | None = None) -> list[QAItem]:
        """Return a subset of questions by id (in dataset order) and/or a max count."""
        items = self.questions
        if ids:
            wanted = set(ids)
            unknown = wanted - {item.id for item in items}
            if unknown:
                msg = f"Unknown question id(s): {', '.join(sorted(unknown))}"
                raise ValueError(msg)
            items = [item for item in items if item.id in wanted]
        if limit is not None:
            items = items[: max(limit, 0)]
        return items


def _read_yaml(path: Path) -> object:
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def load_corpus(path: Path) -> Corpus:
    return Corpus.model_validate(_read_yaml(path))


def load_dataset(path: Path) -> tuple[QADataset, Corpus]:
    """Load a dataset and the corpus it references (path relative to the dataset file)."""
    dataset = QADataset.model_validate(_read_yaml(path))
    corpus = load_corpus((path.parent / dataset.corpus).resolve())
    return dataset, corpus


def validate_dataset(dataset: QADataset, corpus: Corpus) -> list[str]:
    """Cross-check a dataset against its corpus; return human-readable errors (empty = OK).

    Checks unique ids, corpus document ids, page ranges and that every expected quote
    appears verbatim (whitespace/case-insensitive) on the referenced page.
    """
    errors: list[str] = []

    doc_ids = [doc.id for doc in corpus.documents]
    if len(doc_ids) != len(set(doc_ids)):
        errors.append("Duplicate corpus document ids.")

    seen: set[str] = set()
    for item in dataset.questions:
        if item.id in seen:
            errors.append(f"Duplicate question id '{item.id}'.")
        seen.add(item.id)

        for doc_id in item.documents:
            if corpus.get(doc_id) is None:
                errors.append(f"{item.id}: unknown document '{doc_id}'.")

        for passage in item.expected_passages:
            doc = corpus.get(passage.doc)
            if doc is None:
                errors.append(f"{item.id}: passage references unknown document '{passage.doc}'.")
                continue
            if passage.page > len(doc.pages):
                errors.append(
                    f"{item.id}: page {passage.page} out of range for '{passage.doc}' "
                    f"({len(doc.pages)} pages)."
                )
                continue
            if normalize_text(passage.quote) not in normalize_text(doc.pages[passage.page - 1]):
                errors.append(
                    f"{item.id}: quote not found on {passage.doc} p.{passage.page}: "
                    f"'{passage.quote[:60]}'"
                )

        for variants in item.answer_facts:
            if not variants or not all(variant.strip() for variant in variants):
                errors.append(f"{item.id}: empty answer fact variant.")

    return errors
