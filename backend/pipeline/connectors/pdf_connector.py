"""PDF connector with OCR fallback and normalized defect detection.

Example:
    ```python
    connector = PDFConnector("data/projects/42/files/inspection_report.pdf")
    result = connector.run()
    if result.status == "success":
        print(f"{len(result.chunks)} chunks extracted")
    ```
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

import fitz
import pytesseract
from chonkie import TokenChunker
from PIL import Image

from backend.core.config import settings
from backend.pipeline.connectors.base import Chunk, ExtractionResult, FileConnector, ValidationReport


class PDFConnector(FileConnector):
    """Connector that extracts chunked text from native or scanned PDF reports.

    The connector first tries native PDF text extraction and falls back to OCR when
    text quality is below the configured threshold.
    """

    source_type = "pdf"

    _DEFECT_ALIAS_MAP: dict[str, tuple[str, ...]] = {
        "fissure": ("fissure", "crack", "lezard", "lezarde", "scheur"),
        "corrosion": ("corrosion", "rouille", "rust", "roest"),
        "humidite": ("humidite", "infiltration", "moisissure", "moisture", "mold", "schimmel"),
        "spalling": ("spalling", "ecaillage", "delaminage", "delamination"),
        "deformation": ("deformation", "tassement", "affaissement", "settlement", "vervorming"),
    }

    def __init__(self, file_path: str | Path) -> None:
        """Initialize connector with a target PDF path."""
        super().__init__(file_path=file_path)
        self._defect_patterns = self._compile_defect_patterns()
        self._chunker = TokenChunker(
            tokenizer="character",
            chunk_size=settings.CHUNK_SIZE,
            chunk_overlap=settings.CHUNK_OVERLAP,
        )

    def extract(self) -> dict[str, Any]:
        """Extract text page by page with OCR fallback for low-quality pages.

        Returns:
            Dictionary containing extracted page payloads.

        Side effects:
            Reads the source PDF from disk and may invoke the local Tesseract engine.
        """
        self._assert_exists()
        pages: list[dict[str, Any]] = []

        with fitz.open(self.file_path) as document:
            for page_index, page in enumerate(document, start=1):
                native_text = page.get_text("text") or ""
                quality_score = self._compute_quality_score(native_text)
                ocr_fallback = False

                # OCR quality threshold can be tuned per dataset: lower accepts noisier native text,
                # higher triggers OCR more often (better recall, higher runtime cost).
                if quality_score < settings.OCR_QUALITY_THRESHOLD:
                    ocr_fallback = True
                    ocr_text = self._extract_with_ocr(page)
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
            List of chunk objects enriched with page-level metadata.
        """
        chunks: list[Chunk] = []
        chunk_index = 0

        for page_payload in raw.get("pages", []):
            text = str(page_payload.get("text", ""))
            page_chunks = self._chunk_with_chonkie(text)
            for chunk_text in page_chunks:
                metadata = {
                    "page": int(page_payload.get("page", 0)),
                    "chunk_index": chunk_index,
                    "defects": self._detect_defects(chunk_text),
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

    def _extract_with_ocr(self, page: fitz.Page) -> str:
        """Extract page text with Tesseract OCR.

        Parameters:
            page: PyMuPDF page object.

        Returns:
            OCR text or empty string when OCR cannot be performed.
        """
        try:
            pixmap = page.get_pixmap(dpi=settings.OCR_DPI)
            image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            return pytesseract.image_to_string(image, lang=settings.OCR_LANG)
        except Exception:
            return ""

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

    @staticmethod
    def _normalize_text(text: str) -> str:
        """Normalize text for accent-insensitive defect matching."""
        base = unicodedata.normalize("NFKD", text.lower())
        return "".join(char for char in base if not unicodedata.combining(char))

    @classmethod
    def _compile_defect_patterns(cls) -> list[tuple[str, re.Pattern[str]]]:
        """Compile regex patterns for canonical defect labels."""
        compiled: list[tuple[str, re.Pattern[str]]] = []
        for canonical_label, aliases in cls._DEFECT_ALIAS_MAP.items():
            normalized_aliases = [re.escape(cls._normalize_text(alias)) for alias in aliases]
            pattern = re.compile(r"\b(?:" + "|".join(normalized_aliases) + r")\b")
            compiled.append((canonical_label, pattern))
        return compiled

    def _detect_defects(self, chunk_text: str) -> list[str]:
        """Detect normalized defect labels from chunk text."""
        normalized_text = self._normalize_text(chunk_text)
        matches: list[str] = []
        for canonical_label, pattern in self._defect_patterns:
            if pattern.search(normalized_text):
                matches.append(canonical_label)
        return matches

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
