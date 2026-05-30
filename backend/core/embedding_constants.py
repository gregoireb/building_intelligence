"""Embedding-model constants and helpers."""

from __future__ import annotations

DEFAULT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"

_EMBEDDING_MODEL_DIMS: dict[str, int] = {
    "all-MiniLM-L6-v2": 384,
    "sentence-transformers/all-MiniLM-L6-v2": 384,
}


def embedding_dimension_for_model(model_name: str) -> int:
    """Return the expected embedding dimension for a known model name."""
    candidate = model_name.strip()
    if candidate in _EMBEDDING_MODEL_DIMS:
        return _EMBEDDING_MODEL_DIMS[candidate]

    short_name = candidate.rsplit("/", maxsplit=1)[-1]
    if short_name in _EMBEDDING_MODEL_DIMS:
        return _EMBEDDING_MODEL_DIMS[short_name]

    msg = f"Unknown embedding model dimension for model '{model_name}'."
    raise ValueError(msg)

