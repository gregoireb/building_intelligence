"""Integration tests for async ingestion orchestrator."""

from __future__ import annotations

import asyncio
from pathlib import Path

import fitz

from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.database import (
    create_file,
    create_project,
    get_connection,
    init_db,
    list_chunks,
    list_pipeline_runs,
)
from backend.pipeline.orchestrator import ingest_file


def _build_text_pdf(path: Path, text: str) -> None:
    document = fitz.open()
    page = document.new_page()
    box = fitz.Rect(36, 36, page.rect.width - 36, page.rect.height - 36)
    page.insert_textbox(box, text)
    document.save(path)
    document.close()


def test_ingest_file_persists_pdf_chunks_end_to_end(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "integration.sqlite3"
    conn = get_connection(db_path=db_path)
    init_db(conn)

    try:
        project_id = create_project(conn, name="Integration Project")
        pdf_path = tmp_path / "report.pdf"
        _build_text_pdf(
            pdf_path,
            "Facade crack observed near window W2. Minor humidity traces on level 1.",
        )
        file_id = create_file(
            connection=conn,
            project_id=project_id,
            filename=pdf_path.name,
            file_type="pdf",
            file_path=str(pdf_path),
            status="pending",
        )

        embedding_dim = embedding_dimension_for_model("all-MiniLM-L6-v2")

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
            )
        )

        chunks = list_chunks(conn, project_id=project_id, file_id=file_id)
        runs = list_pipeline_runs(conn, project_id=project_id, file_id=file_id)

        assert run_row["status"] == "success"
        assert run_row["chunk_count"] > 0
        assert chunks
        assert runs
        assert runs[0]["status"] == "success"
        assert runs[0]["chunk_count"] == len(chunks)
    finally:
        conn.close()
