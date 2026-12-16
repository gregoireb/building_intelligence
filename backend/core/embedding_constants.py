"""Embedding-model constants and helpers."""

from __future__ import annotations

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"

# Known sentence-transformers models and their output dimension.
# bge-m3 is the default: multilingual (FR/DE/EN reports are common), strong retrieval quality.
_EMBEDDING_MODEL_DIMS: dict[str, int] = {
    "bge-m3": 1024,
    "multilingual-e5-large": 1024,
    "multilingual-e5-base": 768,
    "paraphrase-multilingual-mpnet-base-v2": 768,
    "all-MiniLM-L6-v2": 384,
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

