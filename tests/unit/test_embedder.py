"""Unit tests for sentence-transformer embedding helpers."""

from __future__ import annotations

import math

from backend.rag.embedder import embed_text


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def test_embed_text_returns_384d_vector() -> None:
    """Embedding model should produce 384-dim vectors for single texts."""
    vector = embed_text("Inspection report mentions façade cracking near level 2.")
    assert len(vector) == 384


def test_similar_sentences_have_high_cosine_similarity() -> None:
    """Semantically similar sentences should map to close vectors."""
    first = embed_text("Concrete wall shows visible cracks and moisture infiltration.")
    second = embed_text("There are cracks in the concrete wall with signs of moisture ingress.")
    similarity = _cosine_similarity(first, second)
    # 0.7 is a pragmatic floor for all-MiniLM-L6-v2 on clearly similar construction-domain phrasings;
    # if embedding model/version changes, this threshold may need recalibration.
    assert similarity > 0.7
