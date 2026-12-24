"""Render the synthetic evaluation corpus to native-text PDFs.

PDFs are generated on the fly from `corpus.yaml` rather than committed, so the source
text stays reviewable in diffs and the expected quotes can be checked against it.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas

from backend.eval.dataset import Corpus, CorpusDocument

_MARGIN_PT = 50
_FONT_SIZE = 10
_FONT_NAME = "Helvetica"  # PDF base-14 font: Latin-1 text, nothing embedded
_LINE_HEIGHT = 1.2


def write_text_pdf(
    pages: list[str],
    output: str | Path | BinaryIO,
    *,
    title: str = "",
    subject: str = "",
    margin: float = _MARGIN_PT,
    font_size: float = _FONT_SIZE,
) -> None:
    """Write `pages` (one string per A4 page) as a native-text PDF, word-wrapped in the margins.

    Raises:
        ValueError: a page does not fit on one PDF page.
    """
    width, height = A4
    leading = font_size * _LINE_HEIGHT
    max_lines = int((height - 2 * margin) // leading)
    pdf = canvas.Canvas(str(output) if isinstance(output, Path) else output, pagesize=A4)
    pdf.setTitle(title)
    pdf.setSubject(subject)
    for index, page_text in enumerate(pages, start=1):
        lines: list[str] = []
        for paragraph in page_text.strip().split("\n"):
            lines += simpleSplit(paragraph, _FONT_NAME, font_size, width - 2 * margin) or [""]
        if len(lines) > max_lines:
            msg = f"Page {index} does not fit on one PDF page ({len(lines)} > {max_lines} lines); shorten it."
            raise ValueError(msg)
        text = pdf.beginText(margin, height - margin - font_size)
        text.setFont(_FONT_NAME, font_size, leading)
        for line in lines:
            text.textLine(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()


def render_document(document: CorpusDocument, output_dir: Path) -> Path:
    """Write one corpus document as a PDF (one page per entry) and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / document.filename
    try:
        write_text_pdf(
            document.pages, path, title=document.title, subject="Synthetic evaluation document"
        )
    except ValueError as exc:
        msg = f"'{document.id}': {exc}"
        raise ValueError(msg) from exc
    return path


def render_corpus(corpus: Corpus, output_dir: Path) -> dict[str, Path]:
    """Render every corpus document; return a mapping of document id to PDF path."""
    return {doc.id: render_document(doc, output_dir) for doc in corpus.documents}
