"""Unit tests for upload hardening in backend.core.storage (name, size, type, confinement)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import uuid
from pathlib import Path

import pytest

from backend.core import storage
from backend.core.config import settings
from backend.core.types import SourceType

TENANT = uuid.UUID("12345678-1234-4234-8234-123456789abc")

PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"
IFC_BYTES = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


@pytest.fixture()
def files_dir() -> Path:
    """Directory of project 5 of TENANT under the per-test storage root."""
    return Path(settings.STORAGE_ROOT) / "tenants" / str(TENANT) / "projects" / "5" / "files"


_next_file_id = iter(range(100, 10_000))


def _save(filename: str, content: bytes, *, max_bytes: int = 1024 * 1024, chunk_size: int = 7):
    """Stage then commit an upload, as the upload route does; return (path, detected type)."""
    stream = io.BytesIO(content)

    async def read(size: int) -> bytes:
        return stream.read(size)

    staged = asyncio.run(
        storage.save_upload(
            TENANT,
            5,
            filename,
            read,
            max_bytes=max_bytes,
            allowed_extensions=[".pdf", ".ifc"],
            chunk_size=chunk_size,
        )
    )
    _key, path = storage.commit_upload(staged, next(_next_file_id))
    return path, staged.source_type


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd.pdf", "passwd.pdf"),
        ("..\\..\\windows\\system32\\evil.ifc", "evil.ifc"),
        ("/abs/path/model.IFC", "model.IFC"),
        (".hidden.pdf", "hidden.pdf"),
        ("rapport d'inspection été 2024.pdf", "rapport d_inspection été 2024.pdf"),
        ("bad\x00name\r\n.pdf", "badname.pdf"),
        ("a<b>c|d?.pdf", "a_b_c_d_.pdf"),
        ("trailing.pdf. . ", "trailing.pdf"),
    ],
)
def test_sanitize_filename(raw: str, expected: str) -> None:
    assert storage.sanitize_filename(raw) == expected


@pytest.mark.parametrize("raw", ["", "..", ".", "../", "/", "  ", "\x00"])
def test_sanitize_filename_rejects_empty_names(raw: str) -> None:
    with pytest.raises(storage.UploadRejectedError):
        storage.sanitize_filename(raw)


def test_sanitize_filename_caps_length_and_keeps_extension() -> None:
    name = storage.sanitize_filename("x" * 500 + ".pdf", max_length=50)
    assert len(name) == 50
    assert name.endswith(".pdf")


def test_sniff_source_type() -> None:
    assert storage.sniff_source_type(PDF_BYTES) == SourceType.PDF
    assert storage.sniff_source_type(b"\xef\xbb\xbf\n" + IFC_BYTES) == SourceType.IFC
    assert storage.sniff_source_type(b"MZ\x90\x00 not a pdf") == SourceType.UNKNOWN
    assert storage.sniff_source_type(b"<html>%PDF-") == SourceType.PDF  # header within 1 KiB
    assert storage.sniff_source_type(b" " * 2000 + b"%PDF-") == SourceType.UNKNOWN


def test_save_upload_streams_valid_files(files_dir: Path) -> None:
    pdf_path, pdf_type = _save("report.pdf", PDF_BYTES)
    ifc_path, ifc_type = _save("model.ifc", IFC_BYTES)

    assert (pdf_type, ifc_type) == (SourceType.PDF, SourceType.IFC)
    assert pdf_path.parent == files_dir.resolve()
    assert pdf_path.name.endswith("_report.pdf")
    assert pdf_path.read_bytes() == PDF_BYTES
    assert ifc_path.read_bytes() == IFC_BYTES
    # No temporary file left behind.
    assert sorted(p.name for p in files_dir.iterdir()) == sorted([pdf_path.name, ifc_path.name])


def test_save_upload_hashes_the_streamed_bytes(files_dir: Path) -> None:
    stream = io.BytesIO(PDF_BYTES)

    async def read(size: int) -> bytes:
        return stream.read(size)

    staged = asyncio.run(
        storage.save_upload(TENANT, 5, "report.pdf", read, max_bytes=10_000, allowed_extensions=[".pdf"], chunk_size=3)
    )
    assert staged.sha256 == hashlib.sha256(PDF_BYTES).hexdigest()
    storage.discard_upload(staged)


def test_save_upload_confines_traversal_names(files_dir: Path) -> None:
    path, _ = _save("../../../outside.pdf", PDF_BYTES)

    assert path.parent == files_dir.resolve()
    assert path.name.endswith("_outside.pdf")
    assert not (Path(settings.STORAGE_ROOT) / "outside.pdf").exists()


def test_save_upload_never_overwrites(files_dir: Path) -> None:
    first, _ = _save("report.pdf", PDF_BYTES)
    second, _ = _save("report.pdf", PDF_BYTES + b"v2")

    assert first != second
    assert first.read_bytes() == PDF_BYTES
    assert second.read_bytes() == PDF_BYTES + b"v2"


def test_commit_refuses_an_existing_target(files_dir: Path) -> None:
    first, _ = _save("report.pdf", PDF_BYTES)
    file_id = int(first.name.split("_", 1)[0])
    stream = io.BytesIO(PDF_BYTES + b"other")

    async def read(size: int) -> bytes:
        return stream.read(size)

    staged = asyncio.run(storage.save_upload(TENANT, 5, "report.pdf", read, max_bytes=10_000, allowed_extensions=[".pdf"]))
    with pytest.raises(FileExistsError):
        storage.commit_upload(staged, file_id)
    storage.discard_upload(staged)
    assert first.read_bytes() == PDF_BYTES
    assert sorted(p.name for p in files_dir.iterdir()) == [first.name]


def test_save_upload_rejects_oversized_files(files_dir: Path) -> None:
    with pytest.raises(storage.UploadTooLargeError) as exc_info:
        _save("big.pdf", PDF_BYTES + b"0" * 100, max_bytes=64)

    assert exc_info.value.status_code == 413
    assert list(files_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "content", "status"),
    [
        ("malware.exe", b"MZ\x90\x00", 415),
        ("script.html", b"<script>alert(1)</script>", 415),
        ("fake.pdf", b"<html>not a pdf</html>", 415),
        ("fake.ifc", PDF_BYTES, 415),
        ("empty.pdf", b"", 400),
        ("noextension", PDF_BYTES, 415),
    ],
)
def test_save_upload_rejects_bad_content(files_dir: Path, filename: str, content: bytes, status: int) -> None:
    with pytest.raises(storage.UploadRejectedError) as exc_info:
        _save(filename, content)

    assert exc_info.value.status_code == status
    assert not files_dir.exists() or list(files_dir.iterdir()) == []


@pytest.mark.parametrize("project_id", ["../1", "1/../../x", "-1", "", "١"])
def test_storage_rejects_non_numeric_project_ids(project_id: str) -> None:
    with pytest.raises(storage.StoragePathError):
        storage.save_file(TENANT, project_id, 1, "a.pdf", PDF_BYTES)


@pytest.mark.parametrize("filename", ["../a.pdf", "..", "sub/a.pdf", "a\\b.pdf"])
def test_storage_key_rejects_traversal_names(filename: str) -> None:
    with pytest.raises(ValueError):
        storage.build_storage_key(TENANT, 1, 1, filename)
