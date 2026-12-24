"""Unit tests for the PDF connector extraction flow."""

from __future__ import annotations

import shutil
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from backend.core.config import settings
from backend.eval.corpus import write_text_pdf
from backend.pipeline.connectors import pdf_text
from backend.pipeline.connectors.pdf_connector import PDFConnector


def _build_text_pdf(path: Path, text: str) -> None:
    """Create a minimal text PDF fixture."""
    write_text_pdf([text], path, margin=36, font_size=11)


def test_pdf_connector_produces_chunks_with_neutral_metadata(tmp_path: Path) -> None:
    """Connector should extract chunks with neutral extraction metadata only."""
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

    first_metadata = result.chunks[0].metadata
    assert "page" in first_metadata
    assert "chunk_index" in first_metadata
    assert "page_chunk_index" in first_metadata
    assert "ingestion_id" in first_metadata
    assert "ocr_fallback" in first_metadata
    assert "quality_score" in first_metadata
    assert "defects" not in first_metadata
    assert isinstance(first_metadata["ingestion_id"], str)
    assert first_metadata["ingestion_id"]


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


def test_ocr_fallback_renders_the_page_at_ocr_dpi(tmp_path: Path, monkeypatch) -> None:
    """The OCR path renders each page to an RGB image at OCR_DPI and uses Tesseract's text."""
    pdf_path = tmp_path / "scan.pdf"
    _build_text_pdf(pdf_path, "native text")
    seen: list[Image.Image] = []

    def _fake_ocr(image: Image.Image, lang: str) -> str:
        seen.append(image)
        return "Corrosion read by OCR"

    monkeypatch.setattr(settings, "OCR_QUALITY_THRESHOLD", 1.1)
    monkeypatch.setattr(settings, "OCR_DPI", 144)
    monkeypatch.setattr("backend.pipeline.connectors.pdf_connector.pytesseract.image_to_string", _fake_ocr)

    pages = PDFConnector(pdf_path).extract()["pages"]

    assert pages == [{"page": 1, "text": "Corrosion read by OCR", "ocr_fallback": True, "quality_score": 1.0}]
    (image,) = seen
    assert image.mode == "RGB"
    assert image.size == (round(A4[0] * 2), round(A4[1] * 2))  # 144 dpi = 2 x 72 pt/inch
    assert image.getextrema() != ((255, 255), (255, 255), (255, 255))  # the text was drawn


def test_ocr_failure_keeps_the_native_text(tmp_path: Path, monkeypatch) -> None:
    pdf_path = tmp_path / "broken_ocr.pdf"
    _build_text_pdf(pdf_path, "native text")

    def _broken(*_args, **_kwargs) -> str:
        raise RuntimeError("tesseract is not installed")

    monkeypatch.setattr(settings, "OCR_QUALITY_THRESHOLD", 1.1)
    monkeypatch.setattr("backend.pipeline.connectors.pdf_connector.pytesseract.image_to_string", _broken)

    (page,) = PDFConnector(pdf_path).extract()["pages"]

    assert page["ocr_fallback"] is True
    assert "native text" in page["text"]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract is not installed")
def test_scanned_pdf_is_read_with_tesseract(tmp_path: Path, monkeypatch) -> None:
    """A PDF holding only a picture of text has no text layer: OCR reads it."""
    text_pdf = tmp_path / "text.pdf"
    write_text_pdf(["Severe corrosion on the balcony rebar"], text_pdf, font_size=28)
    document = pdfium.PdfDocument(text_pdf)
    picture = document[0].render(scale=200 / 72).to_pil().convert("RGB")
    document.close()
    scan_pdf = tmp_path / "scan.pdf"
    scan = canvas.Canvas(str(scan_pdf), pagesize=A4)
    scan.drawImage(ImageReader(picture), 0, 0, width=A4[0], height=A4[1])
    scan.save()
    monkeypatch.setattr(settings, "OCR_LANG", "eng")

    (page,) = PDFConnector(scan_pdf).extract()["pages"]

    assert page["ocr_fallback"] is True
    assert "corrosion" in page["text"].lower()


def test_line_end_hyphen_and_symbol_fonts(tmp_path: Path) -> None:
    """PDFium's code for a hyphen at the end of a line is written back as "-" and a line break."""
    pdf_path = tmp_path / "hyphen.pdf"
    pdf = canvas.Canvas(str(pdf_path), pagesize=A4)
    pdf.setFont("Helvetica", 11)
    pdf.drawString(50, 800, "The north facade re-")
    pdf.drawString(50, 786, "vealed cracks near the façade joint.")
    pdf.setFont("Symbol", 11)
    pdf.drawString(50, 770, "\u2022")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(62, 770, "first item")
    pdf.save()

    (page,) = PDFConnector(pdf_path).extract()["pages"]

    assert "re-\nvealed" in page["text"]
    assert "façade" in page["text"]
    assert "\u2022 first item" in page["text"]
    assert "\x02" not in page["text"] and "\r" not in page["text"]
    assert page["ocr_fallback"] is False


@pytest.mark.parametrize(
    ("font", "char", "expected"),
    [
        ("Symbol", "\uf0b7", "•"),
        ("Symbol", "\uf0b1", "±"),
        ("Wingdings-Regular", "\uf0a7", "▪"),
        ("Wingdings", "\uf0fc", "✓"),
        ("ZapfDingbats", "l", "●"),
        ("Helvetica", "l", "l"),
        ("Helvetica", "\uf0b7", "\uf0b7"),
    ],
)
def test_symbol_font_codes_are_mapped(monkeypatch, font: str, char: str, expected: str) -> None:
    monkeypatch.setattr(pdf_text, "_font_name", lambda _text_page, _index: font)
    assert pdf_text._from_symbol_font(None, 0, char) == expected


def test_broken_utf16_codes_become_replacement_characters() -> None:
    codes = [0x41, 0xD835, 0xDC00, 0x0, 0xDC00, 0x42]
    assert "".join(char for _, char in pdf_text._characters(codes)) == "A\U0001d400\ufffd\ufffdB"
