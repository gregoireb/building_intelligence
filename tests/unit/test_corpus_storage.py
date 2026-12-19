"""Unit tests for licensed-corpus storage and citations (ticket #85)."""

from __future__ import annotations

import asyncio
import io
import uuid
from pathlib import Path

import pytest

from backend.core import storage
from backend.core.config import settings
from backend.core.provenance_bundle import CHUNK_SOURCE_TYPES, cited_chunk_ids
from backend.db.corpora import citation_label, corpus_citation

TENANT = uuid.UUID("12345678-1234-4234-8234-123456789abc")
OTHER = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"


def _stage(filename: str, content: bytes, corpus_id: int = 7) -> storage.StagedUpload:
    stream = io.BytesIO(content)

    async def read(size: int) -> bytes:
        return stream.read(size)

    return asyncio.run(
        storage.save_corpus_upload(
            TENANT, corpus_id, filename, read, max_bytes=1024 * 1024, allowed_extensions=settings.CORPUS_UPLOAD_EXTENSIONS
        )
    )


def test_corpus_upload_lands_in_the_tenant_corpus_directory() -> None:
    staged = _stage("../../EN 1990.pdf", PDF_BYTES)
    key, path = storage.commit_upload(staged, 42)
    expected = Path(settings.STORAGE_ROOT) / "tenants" / str(TENANT) / "corpora" / "7" / "files" / "42_EN 1990.pdf"
    assert key == f"tenants/{TENANT}/corpora/7/files/42_EN 1990.pdf"
    assert path == expected.resolve() and path.read_bytes() == PDF_BYTES
    assert storage.get_file_path(TENANT, key) == path
    with pytest.raises(storage.StoragePathError):
        storage.get_file_path(OTHER, key)  # another tenant's key never resolves

    storage.delete_corpus(TENANT, 7)
    assert not expected.parent.parent.exists()


def test_corpus_uploads_accept_pdf_only_by_default() -> None:
    with pytest.raises(storage.UnsupportedUploadError):
        _stage("model.ifc", b"ISO-10303-21;\n")
    with pytest.raises(storage.UnsupportedUploadError):
        _stage("fake.pdf", b"not a pdf")


def test_corpus_storage_keys_reject_bad_ids() -> None:
    assert storage.build_corpus_storage_key(TENANT, 3, 9, "a.pdf") == f"tenants/{TENANT}/corpora/3/files/9_a.pdf"
    with pytest.raises(storage.StoragePathError):
        storage.build_corpus_storage_key(TENANT, "../1", 9, "a.pdf")
    with pytest.raises(ValueError):
        storage.build_corpus_storage_key(TENANT, 3, 9, "../a.pdf")


def test_citation_names_corpus_and_licence_without_notes() -> None:
    row = {
        "corpus_id": 3,
        "corpus_name": "Eurocodes",
        "licence_name": "AFNOR subscription",
        "licensor": "AFNOR",
        "licence_expires_at": None,
        "licence_notes": "internal seat allocation",
        "filename": "EN 1992.pdf",
    }
    citation = corpus_citation(row)
    assert citation == {
        "corpus_id": 3,
        "corpus_name": "Eurocodes",
        "licence_name": "AFNOR subscription",
        "licensor": "AFNOR",
        "licence_expires_at": None,
        "document": "EN 1992.pdf",
    }
    assert citation_label(citation) == "Eurocodes (licensed corpus; licence: AFNOR subscription, AFNOR)"
    assert citation_label({**citation, "licensor": None}) == "Eurocodes (licensed corpus; licence: AFNOR subscription)"


def test_provenance_bundle_counts_cited_corpus_chunks() -> None:
    assert "corpus_chunk" in CHUNK_SOURCE_TYPES
    sources = [{"source_type": "chunk", "source_id": "4"}, {"source_type": "corpus_chunk", "source_id": "9"}]
    assert cited_chunk_ids(sources) == [4, 9]
