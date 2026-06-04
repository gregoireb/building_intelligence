"""Unit tests for chat source mapping helpers."""

from __future__ import annotations

import pytest

from backend.api.routes.chat import _public_route_name, _to_source_chunk


def test_to_source_chunk_maps_distance_to_similarity() -> None:
    mapped = _to_source_chunk(
        {
            "type": "chunk",
            "id": 7,
            "source_type": "pdf",
            "text": "Sample text",
            "metadata": {"page": 2},
            "distance": 0.2,
        }
    )
    assert mapped.source_id == "7"
    assert mapped.source_type == "pdf"
    assert mapped.page == 2
    assert mapped.score == pytest.approx(0.8)


def test_to_source_chunk_clamps_similarity_to_zero() -> None:
    mapped = _to_source_chunk({"type": "chunk", "id": 8, "distance": 1.5})
    assert mapped.score == 0.0


def test_public_route_name_maps_grounded_fallback() -> None:
    assert _public_route_name("grounded_fallback") == "grounded_answer"
    assert _public_route_name("vector_search") == "vector_search"
