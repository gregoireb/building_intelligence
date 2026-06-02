"""Async pipeline orchestrator for end-to-end file ingestion."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from backend.core.config import settings
from backend.core.storage import detect_file_type
from backend.core.types import SourceType
from backend.db.database import (
    create_carbon_report,
    create_chunk,
    create_pipeline_run,
)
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


def _update_file_status(conn: sqlite3.Connection, file_id: int, status: str) -> None:
    conn.execute("UPDATE files SET status = ? WHERE id = ?", (status, file_id))
    conn.commit()


def _build_chunks_for_embedding_storage(chunks: list[Chunk], db_chunk_ids: list[int]) -> list[Chunk]:
    """Create chunk copies with DB ids for sqlite-vec persistence without mutating input."""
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
    conn: sqlite3.Connection,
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


def _insert_carbon_reports(conn: sqlite3.Connection, chunks: list[Chunk], project_id: int, file_id: int) -> int:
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


def _rebuild_project_router(conn: sqlite3.Connection, project_id: int) -> None:
    """Placeholder for project retrieval refresh after ingestion.

    With the current LangGraph tool-calling architecture there is no per-project router
    index to rebuild. We still keep this explicit hook because ingestion can take 10-30s
    and this is where any async post-processing/index refresh should live.
    """
    _ = conn
    _ = project_id


def _load_unembedded_chunks(
    conn: sqlite3.Connection,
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
            WHERE c.project_id = ? AND c.source_type = ? AND e.chunk_id IS NULL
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
            WHERE c.project_id = ? AND c.file_id = ? AND c.source_type = ? AND e.chunk_id IS NULL
            ORDER BY c.id ASC
            """,
            (project_id, file_id, source_type.value),
        ).fetchall()

    chunks: list[Chunk] = []
    for row in rows:
        metadata = json.loads(str(row["metadata"]))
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
    conn: sqlite3.Connection,
    source_type: SourceType = SourceType.API,
    file_id: int | None = None,
) -> int:
    """Embed already-persisted project chunks that do not yet have vectors."""
    pending_chunks = _load_unembedded_chunks(conn, project_id, source_type=source_type, file_id=file_id)
    if not pending_chunks:
        return 0

    embedded_chunks = embed_chunks(pending_chunks)
    return store_embeddings(conn, embedded_chunks)


def ingest_project_address(
    project_id: int,
    address: str,
    conn: sqlite3.Connection,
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
        create_pipeline_run(
            connection=conn,
            project_id=project_id,
            file_id=None,
            status="failed",
            chunk_count=0,
            error_msg=error_msg,
            duration_ms=duration_ms,
        )
        return {
            "project_id": project_id,
            "status": "failed",
            "chunk_count": 0,
            "error_msg": error_msg,
            "duration_ms": duration_ms,
        }

    result: ExtractionResult = connector.run()
    if result.status in {ConnectorStatus.SUCCESS, ConnectorStatus.PARTIAL}:
        status_label = result.status.value
        db_chunk_ids = _insert_chunks_with_ids(
            conn=conn,
            chunks=result.chunks,
            project_id=project_id,
            file_id=None,
            source_type=source_type,
        )
        chunk_count = len(db_chunk_ids)
        if embed_vectors:
            embedding_chunks = _build_chunks_for_embedding_storage(result.chunks, db_chunk_ids)
            embedded_chunks = embed_chunks(embedding_chunks)
            store_embeddings(conn, embedded_chunks)
        _rebuild_project_router(conn, project_id)
        error_msg = result.error_message or ""
    else:
        status_label = "failed"
        if result.error_message:
            error_msg = result.error_message
        elif result.validation.errors:
            error_msg = "; ".join(result.validation.errors)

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
    conn: sqlite3.Connection,
    address: str | None = None,
) -> dict[str, Any]:
    """Ingest one file end-to-end with timeout-safe async orchestration.

    Flow:
    1. Detect source type from file content/extension.
    2. Dispatch to the matching connector.
    3. Run connector lifecycle (`extract -> validate -> to_chunks`).
    4. Embed chunk texts in batch.
    5. Persist chunks and vector embeddings.
    6. Persist carbon reports for IFC sources.
    7. Log pipeline run audit row.
    8. Trigger post-ingestion retrieval refresh hook.
    """
    start = time.perf_counter()
    timeout = _get_timeout_seconds()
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
        create_pipeline_run(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            status="failed",
            chunk_count=0,
            error_msg=error_msg,
            duration_ms=duration_ms,
        )
        _update_file_status(conn, file_id, "failed")
        return {
            "project_id": project_id,
            "file_id": file_id,
            "status": "failed",
            "chunk_count": 0,
            "error_msg": error_msg,
            "duration_ms": duration_ms,
        }

    try:
        # Async pattern: connector extraction + embedding can take seconds, so we run in a
        # worker thread and enforce timeout to avoid blocking request handlers indefinitely.
        result: ExtractionResult = await asyncio.wait_for(asyncio.to_thread(connector.run), timeout=timeout)
    except asyncio.TimeoutError:
        duration_ms = int((time.perf_counter() - start) * 1000)
        create_pipeline_run(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            status="failed",
            chunk_count=0,
            error_msg=f"Ingestion timed out after {timeout} seconds.",
            duration_ms=duration_ms,
        )
        _update_file_status(conn, file_id, "failed")
        return {
            "project_id": project_id,
            "file_id": file_id,
            "status": "failed",
            "chunk_count": 0,
            "error_msg": f"Ingestion timed out after {timeout} seconds.",
            "duration_ms": duration_ms,
        }

    status = result.status
    chunk_count = 0
    error_msg = result.error_message or ""
    if status in {ConnectorStatus.SUCCESS, ConnectorStatus.PARTIAL}:
        status_label = status.value
        embedded = await asyncio.to_thread(embed_chunks, result.chunks)
        db_chunk_ids = _insert_chunks_with_ids(
            conn=conn,
            chunks=embedded,
            project_id=project_id,
            file_id=file_id,
            source_type=source_type,
        )
        chunk_count = len(db_chunk_ids)
        embedding_chunks = _build_chunks_for_embedding_storage(embedded, db_chunk_ids)
        # Keep sqlite writes on the current thread; sqlite connections are thread-bound.
        store_embeddings(conn, embedding_chunks)
        if source_type == SourceType.IFC:
            _insert_carbon_reports(conn, embedded, project_id=project_id, file_id=file_id)
        _rebuild_project_router(conn, project_id)
    elif status in {ConnectorStatus.INVALID, ConnectorStatus.ERROR}:
        status_label = "failed"
        _update_file_status(conn, file_id, "failed")
    else:
        status_label = "failed"
        _update_file_status(conn, file_id, "failed")
        if not error_msg:
            error_msg = f"Unknown connector status: {result.status}"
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
