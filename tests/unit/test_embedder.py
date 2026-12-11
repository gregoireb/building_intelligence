"""Unit tests for sentence-transformer embedding helpers."""

from __future__ import annotations

import math

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.rag.embedder import embed_text


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def test_embed_text_matches_configured_dimension() -> None:
    """Embedding model output must match the dimension stored in pgvector."""
    vector = embed_text("Inspection report mentions façade cracking near level 2.")
    assert len(vector) == embedding_dimension_for_model(settings.EMBEDDING_MODEL)


def test_similar_sentences_have_high_cosine_similarity() -> None:
    """Semantically similar sentences should map to close vectors."""
    first = embed_text("Concrete wall shows visible cracks and moisture infiltration.")
    second = embed_text("There are cracks in the concrete wall with signs of moisture ingress.")
    similarity = _cosine_similarity(first, second)
    # 0.7 is a pragmatic floor for clearly similar construction-domain phrasings with the
    # test model (all-MiniLM-L6-v2); recalibrate if TEST_EMBEDDING_MODEL changes.
    assert similarity > 0.7
