"""Ingestion of licensed-corpus documents (migration core/0014, ticket #85).

Same pipeline as project files (`backend.pipeline.orchestrator.ingest_file`): the connector of
the detected source type (declared by an enabled module) runs `extract -> validate -> to_chunks`
in a worker thread with a timeout, the chunks are embedded, then chunks and vectors are written
in one tenant transaction. Differences: rows go to `corpus_chunks` / `corpus_chunk_embeddings`
(linked to the corpus, not to a project), the outcome is recorded on the `corpus_files` row
(status, chunk count, error), and no project hook runs (no carbon report for a norm).

Tenancy (ADR 0001): the `TenantContext` is captured at enqueue time and passed explicitly; no
transaction is open while parsing or embedding.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import psycopg

from backend.core.storage import detect_file_type
from backend.db.corpora import create_corpus_chunk, set_corpus_file_status, upsert_corpus_chunk_embedding
from backend.db.database import Connection
from backend.db.modules import enabled_module_keys
from backend.db.tenancy import TenantContext, tenant_tx
from backend.modules import registry
from backend.pipeline.connectors.base import ConnectorStatus, ExtractionResult
from backend.pipeline.orchestrator import _get_timeout_seconds
from backend.rag.embedder import embed_chunks

logger = logging.getLogger(__name__)


def _fail(conn: Connection, tenant: TenantContext, corpus_id: int, file_id: int, error_msg: str, start: float) -> dict[str, Any]:
    with tenant_tx(conn, tenant):
        set_corpus_file_status(conn, file_id, "failed", chunk_count=0, error_msg=error_msg)
    return {
        "corpus_id": corpus_id,
        "file_id": file_id,
        "status": "failed",
        "chunk_count": 0,
        "error_msg": error_msg,
        "duration_ms": int((time.perf_counter() - start) * 1000),
    }


async def ingest_corpus_file(
    corpus_id: int,
    file_id: int,
    file_path: Path,
    conn: Connection,
    tenant: TenantContext,
) -> dict[str, Any]:
    """Parse, chunk, embed and store one corpus document; record the outcome on its row."""
    start = time.perf_counter()
    timeout = _get_timeout_seconds()
    with tenant_tx(conn, tenant):
        set_corpus_file_status(conn, file_id, "processing")
        enabled = enabled_module_keys(conn)

    try:
        source_type = detect_file_type(file_path)
        connector = registry.connector_factory(source_type, enabled)(file_path=file_path, address=None)
    except Exception as exc:  # noqa: BLE001 - recorded on the file row
        return _fail(conn, tenant, corpus_id, file_id, str(exc), start)

    try:
        result: ExtractionResult = await asyncio.wait_for(asyncio.to_thread(connector.run), timeout=timeout)
    except asyncio.TimeoutError:
        return _fail(conn, tenant, corpus_id, file_id, f"Ingestion timed out after {timeout} seconds.", start)

    if result.status not in {ConnectorStatus.SUCCESS, ConnectorStatus.PARTIAL}:
        error_msg = result.error_message or "; ".join(result.validation.errors) or "Document could not be parsed."
        return _fail(conn, tenant, corpus_id, file_id, error_msg, start)

    embedded = await asyncio.to_thread(embed_chunks, result.chunks)
    status_label = result.status.value
    vectors = 0
    with tenant_tx(conn, tenant):
        for chunk in embedded:
            metadata = dict(chunk.metadata)
            metadata["chunk_id"] = chunk.chunk_id
            db_chunk_id = create_corpus_chunk(conn, corpus_id, file_id, source_type.value, chunk.text, metadata)
            if chunk.embedding is None:
                continue
            try:
                with conn.transaction():
                    upsert_corpus_chunk_embedding(conn, db_chunk_id, chunk.embedding)
                vectors += 1
            except (psycopg.Error, ValueError) as exc:  # ids only in logs, never chunk text
                logger.warning("Embedding insertion failed for corpus chunk %s: %s", db_chunk_id, exc)
        set_corpus_file_status(
            conn, file_id, status_label, chunk_count=len(embedded), error_msg=result.error_message or None
        )
    return {
        "corpus_id": corpus_id,
        "file_id": file_id,
        "status": status_label,
        "chunk_count": len(embedded),
        "vector_count": vectors,
        "error_msg": result.error_message or "",
        "duration_ms": int((time.perf_counter() - start) * 1000),
    }
