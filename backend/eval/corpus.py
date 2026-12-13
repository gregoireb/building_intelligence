"""Render the synthetic evaluation corpus to native-text PDFs.

PDFs are generated on the fly from `corpus.yaml` rather than committed, so the source
text stays reviewable in diffs and the expected quotes can be checked against it.
"""

from __future__ import annotations

from pathlib import Path

import fitz

from backend.eval.dataset import Corpus, CorpusDocument

_MARGIN_PT = 50
_FONT_SIZE = 10


def render_document(document: CorpusDocument, output_dir: Path) -> Path:
    """Write one corpus document as a PDF (one page per entry) and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / document.filename
    pdf = fitz.open()
    try:
        for index, page_text in enumerate(document.pages, start=1):
            page = pdf.new_page()  # A4 portrait
            box = fitz.Rect(_MARGIN_PT, _MARGIN_PT, page.rect.width - _MARGIN_PT, page.rect.height - _MARGIN_PT)
            overflow = page.insert_textbox(box, page_text.strip(), fontsize=_FONT_SIZE, fontname="helv")
            if overflow < 0:
                msg = f"Page {index} of '{document.id}' does not fit on one PDF page; shorten it."
                raise ValueError(msg)
        pdf.set_metadata({"title": document.title, "subject": "Synthetic evaluation document"})
        pdf.save(path)
    finally:
        pdf.close()
    return path


def render_corpus(corpus: Corpus, output_dir: Path) -> dict[str, Path]:
    """Render every corpus document; return a mapping of document id to PDF path."""
    return {doc.id: render_document(doc, output_dir) for doc in corpus.documents}
