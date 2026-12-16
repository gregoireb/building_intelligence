"""Integration tests for async ingestion orchestrator."""

from __future__ import annotations

import asyncio
from pathlib import Path

import fitz

from backend.core.config import settings
from backend.core.types import SourceType
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.database import (
    create_file,
    create_project,
    get_connection,
    list_chunks,
    list_pipeline_runs,
)
from backend.db.tenancy import tenant_tx
from backend.pipeline.connectors.base import Chunk, ConnectorStatus, ExtractionResult, ValidationReport
from backend.pipeline.orchestrator import embed_project_chunks, ingest_file, ingest_project_address


def _build_text_pdf(path: Path, text: str) -> None:
    document = fitz.open()
    page = document.new_page()
    box = fitz.Rect(36, 36, page.rect.width - 36, page.rect.height - 36)
    page.insert_textbox(box, text)
    document.save(path)
    document.close()


def test_ingest_file_persists_pdf_chunks_end_to_end(tmp_path: Path, monkeypatch, database_url: str, default_tenant) -> None:
    conn = get_connection(database_url)

    try:
        with tenant_tx(conn, default_tenant):
            project_id = create_project(conn, name="Integration Project")
        pdf_path = tmp_path / "report.pdf"
        _build_text_pdf(
            pdf_path,
            "Facade crack observed near window W2. Minor humidity traces on level 1.",
        )
        with tenant_tx(conn, default_tenant):
            file_id = create_file(
                connection=conn,
                project_id=project_id,
                filename=pdf_path.name,
                file_type="pdf",
                file_path=str(pdf_path),
                status="pending",
            )

        embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)

        def _fake_embed_chunks(chunks):
            for chunk in chunks:
                chunk.embedding = [0.01] * embedding_dim
            return chunks

        monkeypatch.setattr("backend.pipeline.orchestrator.embed_chunks", _fake_embed_chunks)

        run_row = asyncio.run(
            ingest_file(
                project_id=project_id,
                file_id=file_id,
                file_path=pdf_path,
                conn=conn,
                tenant=default_tenant,
            )
        )

        with tenant_tx(conn, default_tenant):
            chunks = list_chunks(conn, project_id=project_id, file_id=file_id)
            runs = list_pipeline_runs(conn, project_id=project_id, file_id=file_id)
            status = conn.execute("SELECT status FROM files WHERE id = %s", (file_id,)).fetchone()["status"]
            vectors = conn.execute(
                "SELECT count(*) AS n FROM chunk_embeddings WHERE project_id = %s", (project_id,)
            ).fetchone()["n"]

        assert run_row["status"] == "success"
        assert run_row["chunk_count"] > 0
        assert chunks
        assert runs
        assert runs[0]["status"] == "success"
        assert runs[0]["chunk_count"] == len(chunks)
        assert status == "success"
        assert vectors == len(chunks)
        # No transaction is left open on the background job's connection.
        assert conn.info.transaction_status.name == "IDLE"
    finally:
        conn.close()


def test_ingest_project_address_persists_api_chunks_and_embeddings(
    tmp_path: Path, monkeypatch, database_url: str, default_tenant
) -> None:
    conn = get_connection(database_url)

    try:
        with tenant_tx(conn, default_tenant):
            project_id = create_project(conn, name="Integration API Project", address="12 rue de la Gare Luxembourg")

        class _FakeConnector:
            source_type = SourceType.API

            def run(self) -> ExtractionResult:
                chunk = Chunk(
                    text=(
                        "Building at 12, Avenue de la Gare 1610 Luxembourg; usage: 5025; surface: 491.0 m2; "
                        "cadastral reference: 075D00142001319; year built: unknown; "
                        "coordinates: 49.604090295, 6.133074868."
                    ),
                    source_type=SourceType.API,
                    source_id="geoportail:12 rue de la Gare Luxembourg",
                    metadata={
                        "address": "12, Avenue de la Gare 1610 Luxembourg",
                        "surface_m2": 491.0,
                        "coordinates": [6.133074868, 49.604090295],
                        "cadastral_reference": "075D00142001319",
                        "parcel_objectid": 573958,
                    },
                )
                return ExtractionResult(
                    status=ConnectorStatus.SUCCESS,
                    chunks=[chunk],
                    validation=ValidationReport(is_valid=True),
                )

        monkeypatch.setattr(
            "backend.pipeline.orchestrator._get_connector",
            lambda *_args, **_kwargs: _FakeConnector(),
        )

        embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)

        def _fake_embed_chunks(chunks):
            for chunk in chunks:
                chunk.embedding = [0.01] * embedding_dim
            return chunks

        monkeypatch.setattr("backend.pipeline.orchestrator.embed_chunks", _fake_embed_chunks)

        run_row = ingest_project_address(
            project_id=project_id,
            address="12 rue de la Gare Luxembourg",
            conn=conn,
            tenant=default_tenant,
        )

        with tenant_tx(conn, default_tenant):
            chunks = list_chunks(conn, project_id=project_id)
            runs = list_pipeline_runs(conn, project_id=project_id)
        api_chunks = [chunk for chunk in chunks if chunk["source_type"] == "api"]

        assert run_row["status"] == "success"
        assert run_row["chunk_count"] == 1
        assert api_chunks
        assert api_chunks[0]["metadata"]["cadastral_reference"] == "075D00142001319"
        assert runs
        assert runs[0]["status"] == "success"
        assert runs[0]["file_id"] is None
    finally:
        conn.close()


def test_ingest_project_address_can_defer_embeddings(tmp_path: Path, monkeypatch, database_url: str, default_tenant) -> None:
    conn = get_connection(database_url)

    try:
        with tenant_tx(conn, default_tenant):
            project_id = create_project(conn, name="Deferred API Project", address="12 rue de la Gare Luxembourg")

        class _FakeConnector:
            source_type = SourceType.API

            def run(self) -> ExtractionResult:
                chunk = Chunk(
                    text="Building at 12, Avenue de la Gare 1610 Luxembourg; coordinates: 49.604090295, 6.133074868.",
                    source_type=SourceType.API,
                    source_id="geoportail:12 rue de la Gare Luxembourg",
                    metadata={"coordinates": [6.133074868, 49.604090295]},
                )
                return ExtractionResult(
                    status=ConnectorStatus.SUCCESS,
                    chunks=[chunk],
                    validation=ValidationReport(is_valid=True),
                )

        monkeypatch.setattr(
            "backend.pipeline.orchestrator._get_connector",
            lambda *_args, **_kwargs: _FakeConnector(),
        )

        embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)

        def _fake_embed_chunks(chunks):
            for chunk in chunks:
                chunk.embedding = [0.01] * embedding_dim
            return chunks

        monkeypatch.setattr("backend.pipeline.orchestrator.embed_chunks", _fake_embed_chunks)

        run_row = ingest_project_address(
            project_id=project_id,
            address="12 rue de la Gare Luxembourg",
            conn=conn,
            tenant=default_tenant,
            embed_vectors=False,
        )
        stored_count = embed_project_chunks(project_id=project_id, conn=conn, tenant=default_tenant)

        assert run_row["status"] == "success"
        assert run_row["chunk_count"] == 1
        assert stored_count == 1
    finally:
        conn.close()
