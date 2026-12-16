"""Text embedding helpers using sentence-transformers and pgvector storage.

Model choice:
    The default `BAAI/bge-m3` is an open-source multilingual retrieval model (1024 dims)
    that handles the French, German and English documents typical of building dossiers.
    Any sentence-transformers model listed in `backend.core.embedding_constants` can be
    configured through `EMBEDDING_MODEL`.
"""

from __future__ import annotations

import logging
import math
from functools import lru_cache
from typing import Iterable

import psycopg
from sentence_transformers import SentenceTransformer

from backend.core.config import settings
from backend.db.database import Connection, upsert_chunk_embedding
from backend.pipeline.connectors.base import Chunk

logger = logging.getLogger(__name__)


def _l2_normalize(vector: Iterable[float]) -> list[float]:
    """L2-normalize one vector for stable cosine similarity in vector search."""
    values = [float(value) for value in vector]
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0.0:
        return values
    return [value / norm for value in values]


@lru_cache(maxsize=1)
def load_model() -> SentenceTransformer:
    """Load and cache the sentence-transformer model as a singleton.

    Singleton pattern avoids repeated model warm-up (~500ms+) on every request.
    """
    return SentenceTransformer(settings.EMBEDDING_MODEL)


def embed_text(text: str) -> list[float]:
    """Embed one query text into a normalized vector."""
    model = load_model()
    vector = model.encode(text, convert_to_numpy=False)
    return _l2_normalize(vector)


def embed_chunks(chunks: list[Chunk]) -> list[Chunk]:
    """Batch-embed chunk texts and populate `chunk.embedding`."""
    if not chunks:
        return []

    model = load_model()
    texts = [chunk.text for chunk in chunks]
    vectors = model.encode(
        texts,
        batch_size=max(int(settings.EMBEDDING_BATCH_SIZE), 1),
        convert_to_numpy=False,
    )

    for chunk, vector in zip(chunks, vectors, strict=True):
        chunk.embedding = _l2_normalize(vector)
    return chunks


def store_embeddings(conn: Connection, chunks: list[Chunk]) -> int:
    """Store normalized embeddings into pgvector.

    Expects `chunk.metadata['db_chunk_id']` to map embedding vectors to DB chunk rows.
    Returns number of inserted vectors. Run inside `tenant_tx`: each vector is written in its own
    savepoint, so one failing vector does not abort the surrounding transaction.
    """
    inserted = 0
    for chunk in chunks:
        if chunk.embedding is None:
            continue
        db_chunk_id = chunk.metadata.get("db_chunk_id")
        if db_chunk_id is None:
            continue
        try:
            with conn.transaction():
                upsert_chunk_embedding(conn, int(db_chunk_id), chunk.embedding)
            inserted += 1
        except psycopg.Error as exc:
            logger.warning("Embedding insertion failed for chunk %s: %s", db_chunk_id, exc)
        except ValueError as exc:
            logger.warning("Invalid embedding payload for chunk %s: %s", db_chunk_id, exc)
    return inserted
