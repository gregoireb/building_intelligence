"""Pure metric functions for retrieval and answer evaluation (no DB, no LLM).

Terminology:
    A retrieved chunk is *relevant* to an expected passage when it comes from the same
    document and page and contains (most of) the passage quote. A passage is *covered* at
    rank k when at least one of the top-k chunks is relevant to it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from statistics import mean

from backend.eval.dataset import ExpectedPassage
from backend.eval.text import normalize_text


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    """One chunk as seen by the evaluator: DB id, source document id, page and text."""

    chunk_id: int
    doc: str | None
    page: int | None
    text: str
    distance: float | None = None


# --------------------------------------------------------------------------- passages


def quote_coverage(quote: str, text: str) -> float:
    """Share of `quote` found contiguously in `text` (1.0 = verbatim substring).

    Uses the longest common block so a quote split across two overlapping chunks still
    gets partial credit in each.
    """
    needle = normalize_text(quote)
    haystack = normalize_text(text)
    if not needle:
        return 0.0
    if needle in haystack:
        return 1.0
    matcher = SequenceMatcher(None, needle, haystack, autojunk=False)
    block = matcher.find_longest_match(0, len(needle), 0, len(haystack))
    return block.size / len(needle)


def chunk_supports_passage(chunk: RetrievedChunk, passage: ExpectedPassage, threshold: float) -> bool:
    if chunk.doc != passage.doc or chunk.page != passage.page:
        return False
    return quote_coverage(passage.quote, chunk.text) >= threshold


def relevance_matrix(
    chunks: Sequence[RetrievedChunk],
    passages: Sequence[ExpectedPassage],
    threshold: float,
) -> list[list[bool]]:
    """`matrix[i][j]` is True when chunk i supports passage j."""
    return [[chunk_supports_passage(chunk, passage, threshold) for passage in passages] for chunk in chunks]


def recall_at_k(matrix: Sequence[Sequence[bool]], n_passages: int, k: int) -> float:
    """Fraction of expected passages covered by at least one of the top-k chunks."""
    if n_passages == 0:
        return 0.0
    covered = {j for row in matrix[:k] for j, hit in enumerate(row) if hit}
    return len(covered) / n_passages


def hit_at_k(matrix: Sequence[Sequence[bool]], k: int) -> float:
    """1.0 when any of the top-k chunks is relevant to any expected passage."""
    return 1.0 if any(any(row) for row in matrix[:k]) else 0.0


def reciprocal_rank(matrix: Sequence[Sequence[bool]], k: int) -> float:
    """1 / rank of the first relevant chunk within the top k (0.0 when none)."""
    for rank, row in enumerate(matrix[:k], start=1):
        if any(row):
            return 1.0 / rank
    return 0.0


# --------------------------------------------------------------------------- answers


def _variant_pattern(variant: str) -> re.Pattern[str]:
    normalized = normalize_text(variant, fold_accents=True)
    # Word boundaries on alphanumerics only, so "3 mm" does not match inside "13 mm".
    return re.compile(rf"(?<![\w.,]){re.escape(normalized)}(?!\w)")


def fact_present(answer: str, variants: Iterable[str]) -> bool:
    """True when any accepted surface variant of a fact occurs in the answer."""
    haystack = normalize_text(answer, fold_accents=True)
    return any(_variant_pattern(variant).search(haystack) for variant in variants if variant.strip())


def fact_coverage(answer: str, facts: Sequence[Sequence[str]]) -> tuple[float, list[bool]]:
    """Return (share of facts present, per-fact flags) using lexical matching."""
    if not facts:
        return 0.0, []
    flags = [fact_present(answer, variants) for variants in facts]
    return sum(flags) / len(flags), flags


# Multilingual phrases that signal the assistant declined to answer from the documents.
# Heuristic only: prefer the LLM judge (`--judge`) for reliable abstention labels.
ABSTENTION_MARKERS: tuple[str, ...] = (
    # en
    "could not find",
    "couldn't find",
    "cannot find",
    "can't find",
    "not mentioned",
    "no information",
    "does not contain",
    "do not contain",
    "doesn't contain",
    "not available in",
    "cannot answer",
    "can't answer",
    "unable to answer",
    "unable to find",
    "not enough project data",
    "insufficient",
    "not specified",
    "not provided",
    "no mention",
    "no data",
    "does not mention",
    "do not mention",
    "doesn't mention",
    # fr
    "aucune information",
    "pas d'information",
    "ne mentionne pas",
    "ne mentionnent pas",
    "ne contient pas",
    "ne contiennent pas",
    "n'est pas mentionne",
    "n'est pas indique",
    "n'est pas precise",
    "ne permet pas",
    "ne precise pas",
    "pas mentionne",
    "aucune mention",
    "aucune donnee",
    # de
    "keine angaben",
    "keine informationen",
    "keine information",
    "nicht erwahnt",
    "nicht enthalten",
    "nicht angegeben",
    "liegen keine",
    "enthalt keine",
    "enthalten keine",
    "keine daten",
    # nl
    "geen informatie",
    "niet vermeld",
    "niet genoemd",
    "bevat geen",
    "niet beschikbaar",
    "geen gegevens",
    "wordt niet vermeld",
)


def looks_like_abstention(answer: str) -> bool:
    """Heuristic abstention detector over normalized, accent-folded answer text."""
    text = normalize_text(answer, fold_accents=True)
    if not text:
        return True
    return any(marker in text for marker in ABSTENTION_MARKERS)


def citation_scores(
    cited_ids: Sequence[int],
    chunks_by_id: dict[int, RetrievedChunk],
    passages: Sequence[ExpectedPassage],
    retrieved_ids: Sequence[int],
    threshold: float,
) -> dict[str, float | int | None]:
    """Score the chunk citations attached to an answer.

    - citation_precision: share of cited chunks that support an expected passage
      (None for unanswerable questions, which have no expected passages);
    - citation_recall: share of expected passages supported by at least one citation;
    - cited_in_retrieved: share of cited chunks that are among the evaluator's top-k
      retrieval (detects citations the retriever would not have surfaced).
    """
    cited = [chunks_by_id[cid] for cid in dict.fromkeys(cited_ids) if cid in chunks_by_id]
    matrix = relevance_matrix(cited, passages, threshold)
    n_cited = len(cited)
    retrieved = set(retrieved_ids)
    return {
        "n_citations": n_cited,
        "citation_precision": (
            (sum(1 for row in matrix if any(row)) / n_cited) if passages and n_cited else None
        ),
        "citation_recall": recall_at_k(matrix, len(passages), len(matrix)) if passages else None,
        "cited_in_retrieved": (
            sum(1 for chunk in cited if chunk.chunk_id in retrieved) / n_cited if n_cited else None
        ),
    }


# --------------------------------------------------------------------------- aggregation


def mean_or_none(values: Iterable[float | None]) -> float | None:
    present = [float(value) for value in values if value is not None]
    return round(mean(present), 4) if present else None
