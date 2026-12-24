"""PDF connector with OCR fallback and neutral chunk extraction.

Example:
    ```python
    connector = PDFConnector("data/projects/42/files/inspection_report.pdf")
    result = connector.run()
    if result.status == "success":
        print(f"{len(result.chunks)} chunks extracted")
    ```
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import pypdfium2 as pdfium
import pytesseract
from chonkie import TokenChunker
from PIL import Image

from backend.core.config import settings
from backend.core.types import SourceType
from backend.pipeline.connectors.base import Chunk, ExtractionResult, FileConnector, ValidationReport
from backend.pipeline.connectors.pdf_text import page_text

logger = logging.getLogger(__name__)

# PDFium is not thread-safe: every pypdfium2 call of this process goes through this lock
# (connectors run in worker threads when the parser sandbox is disabled). OCR runs outside it.
_PDFIUM_LOCK = threading.Lock()
_PDF_POINTS_PER_INCH = 72


class PDFConnector(FileConnector):
    """Connector that extracts chunked text from native or scanned PDF reports.

    The connector first tries native PDF text extraction and falls back to OCR when
    text quality is below the configured threshold.
    """

    source_type = SourceType.PDF

    def __init__(self, file_path: str | Path) -> None:
        """Initialize connector with a target PDF path."""
        super().__init__(file_path=file_path)
        if not self.source_id:
            msg = "source_id must be initialized by FileConnector."
            raise ValueError(msg)
        self.ingestion_id = uuid4().hex
        self._chunker = self._build_chunker()

    def extract(self) -> dict[str, Any]:
        """Extract text page by page with OCR fallback for low-quality pages.

        Returns:
            Dictionary containing extracted page payloads.

        Side effects:
            Reads the source PDF from disk and may invoke the local Tesseract engine.
        """
        self._assert_exists()
        pages: list[dict[str, Any]] = []

        with _PDFIUM_LOCK:
            document = pdfium.PdfDocument(self.file_path)
            page_count = len(document)
        try:
            for page_index in range(1, page_count + 1):
                native_text = self._extract_native_text(document, page_index - 1)
                quality_score = self._compute_quality_score(native_text)
                ocr_fallback = False

                # OCR quality threshold can be tuned per dataset: lower accepts noisier native text,
                # higher triggers OCR more often (better recall, higher runtime cost).
                if quality_score < settings.OCR_QUALITY_THRESHOLD:
                    ocr_fallback = True
                    ocr_text = self._extract_with_ocr(document, page_index - 1)
                    if ocr_text.strip():
                        native_text = ocr_text
                        quality_score = self._compute_quality_score(native_text)

                pages.append(
                    {
                        "page": page_index,
                        "text": native_text,
                        "ocr_fallback": ocr_fallback,
                        "quality_score": round(quality_score, 4),
                    }
                )
        finally:
            with _PDFIUM_LOCK:
                document.close()

        return {"pages": pages}

    def validate(self, raw: dict[str, Any]) -> ValidationReport:
        """Validate extracted PDF payload consistency and basic quality.

        Parameters:
            raw: Payload produced by `extract`.

        Returns:
            Validation report describing extraction health.
        """
        errors: list[str] = []
        warnings: list[str] = []

        pages = raw.get("pages", [])
        if not pages:
            errors.append("No pages were extracted from PDF.")
            return ValidationReport(is_valid=False, errors=errors, warnings=warnings, stats={"pages": 0})

        non_empty_pages = sum(1 for page in pages if str(page.get("text", "")).strip())
        ocr_pages = sum(1 for page in pages if bool(page.get("ocr_fallback")))
        low_quality_pages = sum(
            1 for page in pages if float(page.get("quality_score", 0.0)) < settings.OCR_QUALITY_THRESHOLD
        )

        if non_empty_pages == 0:
            errors.append("No textual content extracted from any page.")
        if ocr_pages > 0:
            warnings.append(f"OCR fallback used on {ocr_pages} page(s).")
        if low_quality_pages > 0:
            warnings.append(f"{low_quality_pages} page(s) remain below OCR quality threshold.")

        return ValidationReport(
            is_valid=not errors,
            errors=errors,
            warnings=warnings,
            stats={
                "pages": len(pages),
                "non_empty_pages": non_empty_pages,
                "ocr_pages": ocr_pages,
                "low_quality_pages": low_quality_pages,
            },
        )

    def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
        """Transform extracted page text into normalized chunks.

        Parameters:
            raw: Payload produced by `extract`.

        Returns:
            List of chunk objects enriched with extraction metadata.
        """
        chunks: list[Chunk] = []
        chunk_index = 0

        for page_payload in raw.get("pages", []):
            text = str(page_payload.get("text", ""))
            page_chunks = self._chunk_with_chonkie(text)
            for page_chunk_index, chunk_text in enumerate(page_chunks):
                metadata = {
                    "page": int(page_payload.get("page", 0)),
                    "chunk_index": chunk_index,
                    "page_chunk_index": page_chunk_index,
                    "ingestion_id": self.ingestion_id,
                    "ocr_fallback": bool(page_payload.get("ocr_fallback", False)),
                    "quality_score": float(page_payload.get("quality_score", 0.0)),
                }
                chunks.append(
                    Chunk(
                        text=chunk_text,
                        source_type=self.source_type,
                        source_id=self.source_id,
                        metadata=metadata,
                    )
                )
                chunk_index += 1
        return chunks

    def run(self) -> ExtractionResult:
        """Run connector lifecycle via base orchestration."""
        return super().run()

    @staticmethod
    def _extract_native_text(document: pdfium.PdfDocument, page_number: int) -> str:
        """Return the text layer of one page (0-based `page_number`)."""
        with _PDFIUM_LOCK:
            page = document[page_number]
            try:
                text_page = page.get_textpage()
                try:
                    return page_text(text_page)
                finally:
                    text_page.close()
            finally:
                page.close()

    def _extract_with_ocr(self, document: pdfium.PdfDocument, page_number: int) -> str:
        """Extract page text with Tesseract OCR.

        Parameters:
            document: Open PDFium document.
            page_number: 0-based index of the page, rendered at OCR_DPI.

        Returns:
            OCR text or empty string when OCR cannot be performed.
        """
        try:
            image = self._render_page(document, page_number)
            return pytesseract.image_to_string(image, lang=settings.OCR_LANG)
        except Exception as exc:
            logger.exception("OCR extraction failed for %s: %s", self.file_path, exc)
            return ""

    @staticmethod
    def _render_page(document: pdfium.PdfDocument, page_number: int) -> Image.Image:
        """Render one page to an RGB image at OCR_DPI, detached from PDFium's memory."""
        with _PDFIUM_LOCK:
            page = document[page_number]
            try:
                bitmap = page.render(scale=settings.OCR_DPI / _PDF_POINTS_PER_INCH)
                try:
                    return bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
            finally:
                page.close()

    @staticmethod
    def _compute_quality_score(text: str) -> float:
        """Compute a simple printable-character quality score for extracted text."""
        candidate = text.strip()
        if not candidate:
            return 0.0
        non_space_chars = [char for char in candidate if not char.isspace()]
        if not non_space_chars:
            return 0.0
        printable_count = sum(1 for char in non_space_chars if char.isprintable())
        return printable_count / len(non_space_chars)

    def _chunk_with_chonkie(self, text: str) -> list[str]:
        """Split text into overlapping chunks using Chonkie TokenChunker.

        Note:
            Character-token chunking may still break semantic structures in multi-column PDFs
            and tabular layouts; specialized layout-aware parsers can improve this later.
        """
        cleaned = " ".join(text.split())
        if not cleaned:
            return []
        return [chunk.text.strip() for chunk in self._chunker.chunk(cleaned) if chunk.text.strip()]

    @staticmethod
    def _build_chunker() -> TokenChunker:
        """Build a Chonkie chunker and fallback safely if tokenizer argument is unsupported."""
        chunk_size = max(int(settings.CHUNK_SIZE), 1)
        chunk_overlap = int(settings.CHUNK_OVERLAP)
        if chunk_overlap < 0:
            chunk_overlap = 0
        if chunk_overlap >= chunk_size:
            logger.warning(
                "CHUNK_OVERLAP (%s) >= CHUNK_SIZE (%s). Clamping overlap to %s.",
                chunk_overlap,
                chunk_size,
                chunk_size - 1,
            )
            chunk_overlap = chunk_size - 1

        try:
            return TokenChunker(
                tokenizer="character",
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        except Exception as exc:
            logger.warning(
                "TokenChunker tokenizer='character' unsupported (%s). Falling back to default tokenizer.",
                exc,
            )
            return TokenChunker(
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
