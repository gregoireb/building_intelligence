"""Unit tests for the PDF connector extraction and defect detection flow."""

from __future__ import annotations

from pathlib import Path

import fitz

from backend.pipeline.connectors.pdf_connector import PDFConnector


def _build_text_pdf(path: Path, text: str) -> None:
    """Create a minimal text PDF fixture."""
    document = fitz.open()
    page = document.new_page()
    text_box = fitz.Rect(36, 36, page.rect.width - 36, page.rect.height - 36)
    page.insert_textbox(text_box, text)
    document.save(path)
    document.close()


def test_pdf_connector_produces_chunks_and_detects_defects(tmp_path: Path) -> None:
    """Connector should extract text chunks and map defect aliases to canonical labels."""
    pdf_path = tmp_path / "inspection.pdf"
    content = (
        "Visual check reports a crack with rust and infiltration. "
        "Spalling appears near column C3 with slight settlement."
    )
    _build_text_pdf(pdf_path, content)

    connector = PDFConnector(pdf_path)
    result = connector.run()

    assert result.status == "success"
    assert result.validation.is_valid
    assert result.chunks

    defects = {
        defect
        for chunk in result.chunks
        for defect in chunk.metadata.get("defects", [])
    }
    assert {"fissure", "corrosion", "humidite", "spalling", "deformation"}.issubset(defects)

    first_metadata = result.chunks[0].metadata
    assert "page" in first_metadata
    assert "chunk_index" in first_metadata
    assert "ocr_fallback" in first_metadata
    assert "quality_score" in first_metadata


def test_pdf_connector_uses_ocr_fallback_when_threshold_forced(tmp_path: Path, monkeypatch) -> None:
    """OCR fallback flag should be set when threshold guarantees fallback path."""
    pdf_path = tmp_path / "ocr_test.pdf"
    _build_text_pdf(pdf_path, "simple native text")

    monkeypatch.setattr("backend.pipeline.connectors.pdf_connector.settings.OCR_QUALITY_THRESHOLD", 1.1)
    connector = PDFConnector(pdf_path)
    result = connector.run()

    assert result.status == "success"
    assert result.chunks
    assert all(bool(chunk.metadata["ocr_fallback"]) for chunk in result.chunks)
