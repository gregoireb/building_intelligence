"""Async pipeline orchestrator for end-to-end file ingestion.

Tenancy (ADR 0001): every entry point receives the `TenantContext` explicitly (background jobs
capture it when they are enqueued). Database writes run in short `tenant_tx` transactions, one
per write phase; connector runs (parsing, OCR, Geoportail calls) and embedding run outside any
transaction, since they can take up to PIPELINE_TIMEOUT_SECONDS.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from backend.core.config import settings
from backend.core.storage import detect_file_type
from backend.core.types import SourceType
from backend.db.database import (
    Connection,
    create_carbon_report,
    create_chunk,
    create_pipeline_run,
    json_value,
)
from backend.db.tenancy import TenantContext, tenant_tx
from backend.pipeline.connectors.base import Chunk, ConnectorStatus, DataConnector, ExtractionResult
from backend.pipeline.connectors.geoportail_connector import GeoportailConnector
from backend.pipeline.connectors.ifc_connector import IFCConnector
from backend.pipeline.connectors.pdf_connector import PDFConnector
from backend.rag.embedder import embed_chunks, store_embeddings

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 60


def _get_timeout_seconds() -> int:
    value = getattr(settings, "PIPELINE_TIMEOUT_SECONDS", _DEFAULT_TIMEOUT_SECONDS)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT_SECONDS
    return max(parsed, 1)


def _get_connector(
    source_type: SourceType,
    file_path: Path | None,
    address: str | None = None,
) -> DataConnector:
    if source_type == SourceType.PDF:
        if file_path is None:
            msg = "file_path is required for PDF ingestion."
            raise ValueError(msg)
        return PDFConnector(file_path=file_path)
    if source_type == SourceType.IFC:
        if file_path is None:
            msg = "file_path is required for IFC ingestion."
            raise ValueError(msg)
        return IFCConnector(file_path=file_path)
    if source_type == SourceType.API:
        if not address or not address.strip():
            msg = "address is required for API ingestion."
            raise ValueError(msg)
        return GeoportailConnector(address=address.strip())
    msg = f"Unsupported source type: {source_type.value}"
    raise ValueError(msg)


def _update_file_status(conn: Connection, file_id: int, status: str) -> None:
    conn.execute("UPDATE files SET status = %s WHERE id = %s", (status, file_id))


def _build_chunks_for_embedding_storage(chunks: list[Chunk], db_chunk_ids: list[int]) -> list[Chunk]:
    """Create chunk copies with DB ids for vector persistence without mutating input."""
    output: list[Chunk] = []
    for chunk, db_chunk_id in zip(chunks, db_chunk_ids, strict=False):
        metadata = dict(chunk.metadata)
        metadata["db_chunk_id"] = db_chunk_id
        output.append(
            Chunk(
                text=chunk.text,
                source_type=chunk.source_type,
                source_id=chunk.source_id,
                metadata=metadata,
                embedding=chunk.embedding,
                chunk_id=chunk.chunk_id,
            )
        )
    return output


def _insert_chunks_with_ids(
    conn: Connection,
    chunks: list[Chunk],
    project_id: int,
    file_id: int | None,
    source_type: SourceType,
) -> list[int]:
    chunk_ids: list[int] = []
    for chunk in chunks:
        metadata = dict(chunk.metadata)
        metadata["chunk_id"] = chunk.chunk_id
        db_chunk_id = create_chunk(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            source_type=source_type.value,
            text=chunk.text,
            metadata=metadata,
        )
        chunk_ids.append(db_chunk_id)
    return chunk_ids


def _insert_carbon_reports(conn: Connection, chunks: list[Chunk], project_id: int, file_id: int) -> int:
    inserted = 0
    for chunk in chunks:
        metadata = chunk.metadata
        carbon_value = metadata.get("carbon_kgco2e")
        if not isinstance(carbon_value, (int, float)):
            continue
        volume = metadata.get("volume_m3")
        volume_m3 = float(volume) if isinstance(volume, (int, float)) else 0.0
        materials = metadata.get("materials")
        material = "unknown"
        if isinstance(materials, list) and materials:
            material = str(materials[0])
        create_carbon_report(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            material=material,
            volume_m3=volume_m3,
            carbon_kgco2e=float(carbon_value),
            factor_source="generic_ifc_factor",
        )
        inserted += 1
    return inserted


def _rebuild_project_router(conn: Connection, project_id: int) -> None:
    """Placeholder for project retrieval refresh after ingestion.

    With the current tool-calling agent architecture there is no per-project router
    index to rebuild. We still keep this explicit hook because ingestion can take 10-30s
    and this is where any async post-processing/index refresh should live.
    """
    _ = conn
    _ = project_id


def _load_unembedded_chunks(
    conn: Connection,
    project_id: int,
    source_type: SourceType,
    file_id: int | None = None,
) -> list[Chunk]:
    """Load persisted chunks that do not yet have a vector embedding."""
    if file_id is None:
        rows = conn.execute(
            """
            SELECT c.id, c.source_type, c.text, c.metadata
            FROM chunks c
            LEFT JOIN chunk_embeddings e ON e.chunk_id = c.id
            WHERE c.project_id = %s AND c.source_type = %s AND e.chunk_id IS NULL
            ORDER BY c.id ASC
            """,
            (project_id, source_type.value),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT c.id, c.source_type, c.text, c.metadata
            FROM chunks c
            LEFT JOIN chunk_embeddings e ON e.chunk_id = c.id
            WHERE c.project_id = %s AND c.file_id = %s AND c.source_type = %s AND e.chunk_id IS NULL
            ORDER BY c.id ASC
            """,
            (project_id, file_id, source_type.value),
        ).fetchall()

    chunks: list[Chunk] = []
    for row in rows:
        metadata = dict(json_value(row["metadata"], {}))
        metadata["db_chunk_id"] = int(row["id"])
        chunk_id = metadata.get("chunk_id")
        chunks.append(
            Chunk(
                text=str(row["text"]),
                source_type=source_type,
                source_id=f"{source_type.value}:{row['id']}",
                metadata=metadata,
                chunk_id=str(chunk_id) if chunk_id else "",
            )
        )
    return chunks


def embed_project_chunks(
    project_id: int,
    conn: Connection,
    tenant: TenantContext,
    source_type: SourceType = SourceType.API,
    file_id: int | None = None,
) -> int:
    """Embed already-persisted project chunks that do not yet have vectors."""
    with tenant_tx(conn, tenant):
        pending_chunks = _load_unembedded_chunks(conn, project_id, source_type=source_type, file_id=file_id)
    if not pending_chunks:
        return 0

    embedded_chunks = embed_chunks(pending_chunks)
    with tenant_tx(conn, tenant):
        return store_embeddings(conn, embedded_chunks)


def _record_failed_run(
    conn: Connection,
    tenant: TenantContext,
    project_id: int,
    file_id: int | None,
    error_msg: str,
    duration_ms: int,
) -> None:
    with tenant_tx(conn, tenant):
        create_pipeline_run(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            status="failed",
            chunk_count=0,
            error_msg=error_msg,
            duration_ms=duration_ms,
        )
        if file_id is not None:
            _update_file_status(conn, file_id, "failed")


def ingest_project_address(
    project_id: int,
    address: str,
    conn: Connection,
    tenant: TenantContext,
    embed_vectors: bool = True,
) -> dict[str, Any]:
    """Enrich one project from its address and optionally embed persisted chunks."""
    start = time.perf_counter()
    source_type = SourceType.API
    chunk_count = 0
    error_msg = ""

    try:
        connector = _get_connector(source_type=source_type, file_path=None, address=address)
    except Exception as exc:
        duration_ms = int((time.perf_counter() - start) * 1000)
        error_msg = str(exc)
        _record_failed_run(conn, tenant, project_id, None, error_msg, duration_ms)
        return {
            "project_id": project_id,
            "status": "failed",
            "chunk_count": 0,
            "error_msg": error_msg,
            "duration_ms": duration_ms,
        }

    result: ExtractionResult = connector.run()  # network call: no transaction open
    embedded_chunks: list[Chunk] = []
    if result.status in {ConnectorStatus.SUCCESS, ConnectorStatus.PARTIAL}:
        status_label = result.status.value
        if embed_vectors:
            embedded_chunks = embed_chunks(result.chunks)
        error_msg = result.error_message or ""
    else:
        status_label = "failed"
        if result.error_message:
            error_msg = result.error_message
        elif result.validation.errors:
            error_msg = "; ".join(result.validation.errors)

    with tenant_tx(conn, tenant):
        if status_label != "failed":
            db_chunk_ids = _insert_chunks_with_ids(
                conn=conn,
                chunks=result.chunks,
                project_id=project_id,
                file_id=None,
                source_type=source_type,
            )
            chunk_count = len(db_chunk_ids)
            if embed_vectors:
                store_embeddings(conn, _build_chunks_for_embedding_storage(embedded_chunks, db_chunk_ids))
            _rebuild_project_router(conn, project_id)
        duration_ms = int((time.perf_counter() - start) * 1000)
        create_pipeline_run(
            connection=conn,
            project_id=project_id,
            file_id=None,
            status=status_label,
            chunk_count=chunk_count,
            error_msg=error_msg or None,
            duration_ms=duration_ms,
        )
    return {
        "project_id": project_id,
        "status": status_label,
        "chunk_count": chunk_count,
        "error_msg": error_msg,
        "duration_ms": duration_ms,
    }


async def ingest_file(
    project_id: int,
    file_id: int,
    file_path: Path | None,
    conn: Connection,
    tenant: TenantContext,
    address: str | None = None,
) -> dict[str, Any]:
    """Ingest one file end-to-end with timeout-safe async orchestration.

    Flow:
    1. Mark the file `processing` (own transaction).
    2. Detect source type from file content/extension and pick the connector.
    3. Run connector lifecycle (`extract -> validate -> to_chunks`) in a worker thread, with a
       timeout and no transaction open.
    4. Embed chunk texts in batch (no transaction open).
    5. In one tenant transaction: persist chunks, vectors, carbon reports (IFC), the file status
       and the pipeline run audit row.
    6. Trigger post-ingestion retrieval refresh hook.
    """
    start = time.perf_counter()
    timeout = _get_timeout_seconds()
    with tenant_tx(conn, tenant):
        _update_file_status(conn, file_id, "processing")

    try:
        if address and address.strip():
            source_type = SourceType.API
        else:
            if file_path is None:
                msg = "file_path is required when address is not provided."
                raise ValueError(msg)
            source_type = detect_file_type(file_path)
        connector = _get_connector(source_type, file_path, address=address)
    except Exception as exc:
        duration_ms = int((time.perf_counter() - start) * 1000)
        error_msg = str(exc)
        _record_failed_run(conn, tenant, project_id, file_id, error_msg, duration_ms)
        return {
            "project_id": project_id,
            "file_id": file_id,
            "status": "failed",
            "chunk_count": 0,
            "error_msg": error_msg,
            "duration_ms": duration_ms,
        }

    try:
        # Connector extraction can take seconds: run it in a worker thread with a timeout so
        # request handlers are never blocked, and without holding a transaction.
        result: ExtractionResult = await asyncio.wait_for(asyncio.to_thread(connector.run), timeout=timeout)
    except asyncio.TimeoutError:
        duration_ms = int((time.perf_counter() - start) * 1000)
        error_msg = f"Ingestion timed out after {timeout} seconds."
        _record_failed_run(conn, tenant, project_id, file_id, error_msg, duration_ms)
        return {
            "project_id": project_id,
            "file_id": file_id,
            "status": "failed",
            "chunk_count": 0,
            "error_msg": error_msg,
            "duration_ms": duration_ms,
        }

    status = result.status
    chunk_count = 0
    error_msg = result.error_message or ""
    embedded: list[Chunk] = []
    if status in {ConnectorStatus.SUCCESS, ConnectorStatus.PARTIAL}:
        status_label = status.value
        embedded = await asyncio.to_thread(embed_chunks, result.chunks)
    else:
        status_label = "failed"
        if status not in {ConnectorStatus.INVALID, ConnectorStatus.ERROR} and not error_msg:
            error_msg = f"Unknown connector status: {result.status}"

    with tenant_tx(conn, tenant):
        if status_label != "failed":
            db_chunk_ids = _insert_chunks_with_ids(
                conn=conn,
                chunks=embedded,
                project_id=project_id,
                file_id=file_id,
                source_type=source_type,
            )
            chunk_count = len(db_chunk_ids)
            store_embeddings(conn, _build_chunks_for_embedding_storage(embedded, db_chunk_ids))
            if source_type == SourceType.IFC:
                _insert_carbon_reports(conn, embedded, project_id=project_id, file_id=file_id)
            _rebuild_project_router(conn, project_id)
        _update_file_status(conn, file_id, status_label)
        duration_ms = int((time.perf_counter() - start) * 1000)
        create_pipeline_run(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            status=status_label,
            chunk_count=chunk_count,
            error_msg=error_msg,
            duration_ms=duration_ms,
        )
    return {
        "project_id": project_id,
        "file_id": file_id,
        "status": status_label,
        "chunk_count": chunk_count,
        "error_msg": error_msg,
        "duration_ms": duration_ms,
    }
