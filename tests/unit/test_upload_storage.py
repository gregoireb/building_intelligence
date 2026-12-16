"""Unit tests for upload hardening in backend.core.storage (name, size, type, confinement)."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest

from backend.core import storage
from backend.core.types import SourceType

PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"
IFC_BYTES = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


@pytest.fixture()
def project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "projects"
    monkeypatch.setattr(storage, "PROJECT_FILES_DIR", root)
    return root


def _save(filename: str, content: bytes, *, max_bytes: int = 1024 * 1024, chunk_size: int = 7):
    stream = io.BytesIO(content)

    async def read(size: int) -> bytes:
        return stream.read(size)

    return asyncio.run(
        storage.save_upload(
            5,
            filename,
            read,
            max_bytes=max_bytes,
            allowed_extensions=[".pdf", ".ifc"],
            chunk_size=chunk_size,
        )
    )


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


def test_save_upload_streams_valid_files(project_root: Path) -> None:
    pdf_path, pdf_type = _save("report.pdf", PDF_BYTES)
    ifc_path, ifc_type = _save("model.ifc", IFC_BYTES)

    assert (pdf_type, ifc_type) == (SourceType.PDF, SourceType.IFC)
    assert pdf_path == project_root / "5" / "files" / "report.pdf"
    assert pdf_path.read_bytes() == PDF_BYTES
    assert ifc_path.read_bytes() == IFC_BYTES
    # No temporary file left behind.
    assert sorted(p.name for p in (project_root / "5" / "files").iterdir()) == ["model.ifc", "report.pdf"]


def test_save_upload_confines_traversal_names(project_root: Path) -> None:
    path, _ = _save("../../../outside.pdf", PDF_BYTES)

    assert path.parent == project_root / "5" / "files"
    assert path.name == "outside.pdf"
    assert not (project_root.parent / "outside.pdf").exists()


def test_save_upload_never_overwrites(project_root: Path) -> None:
    first, _ = _save("report.pdf", PDF_BYTES)
    second, _ = _save("report.pdf", PDF_BYTES + b"v2")

    assert first.name == "report.pdf"
    assert second.name == "report-1.pdf"
    assert first.read_bytes() == PDF_BYTES


def test_save_upload_rejects_oversized_files(project_root: Path) -> None:
    with pytest.raises(storage.UploadTooLargeError) as exc_info:
        _save("big.pdf", PDF_BYTES + b"0" * 100, max_bytes=64)

    assert exc_info.value.status_code == 413
    assert list((project_root / "5" / "files").iterdir()) == []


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
def test_save_upload_rejects_bad_content(
    project_root: Path, filename: str, content: bytes, status: int
) -> None:
    with pytest.raises(storage.UploadRejectedError) as exc_info:
        _save(filename, content)

    assert exc_info.value.status_code == status
    files_dir = project_root / "5" / "files"
    assert not files_dir.exists() or list(files_dir.iterdir()) == []


@pytest.mark.parametrize("project_id", ["../1", "1/../../x", "-1", ""])
def test_storage_rejects_non_numeric_project_ids(project_root: Path, project_id: str) -> None:
    with pytest.raises(storage.StoragePathError):
        storage.save_file(project_id, "a.pdf", PDF_BYTES)


@pytest.mark.parametrize("filename", ["../a.pdf", "..", "sub/a.pdf"])
def test_delete_file_rejects_traversal(project_root: Path, filename: str) -> None:
    with pytest.raises(ValueError):
        storage.delete_file(1, filename)
