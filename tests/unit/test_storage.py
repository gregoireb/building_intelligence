"""Unit tests for local project file storage helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core import storage
from backend.core.types import SourceType


@pytest.fixture()
def project_root(tmp_path: Path, monkeypatch):
    """Redirect project storage to an isolated temporary directory."""
    root = tmp_path / "projects"
    monkeypatch.setattr(storage, "PROJECT_FILES_DIR", root)
    return root


def test_save_get_list_delete_roundtrip(project_root: Path) -> None:
    """Saving, listing, getting, and deleting a file should work end-to-end."""
    saved_path = storage.save_file(project_id=12, filename="rapport_2022.pdf", content=b"hello")
    expected_path = project_root / "12" / "files" / "rapport_2022.pdf"

    assert saved_path == expected_path
    assert saved_path.exists()

    listed = storage.list_files(project_id=12)
    assert listed == [expected_path]

    fetched = storage.get_file_path(project_id=12, filename="rapport_2022.pdf")
    assert fetched == expected_path

    storage.delete_file(project_id=12, filename="rapport_2022.pdf")
    assert storage.list_files(project_id=12) == []
    with pytest.raises(FileNotFoundError):
        storage.get_file_path(project_id=12, filename="rapport_2022.pdf")


def test_save_file_requires_bytes(project_root: Path) -> None:
    """Storage save helper should only accept bytes payloads."""
    with pytest.raises(TypeError, match="content must be bytes"):
        storage.save_file(project_id=12, filename="report.txt", content="hello")  # type: ignore[arg-type]


def test_detect_file_type_by_magic_bytes(project_root: Path) -> None:
    """Magic byte detection should identify PDF and IFC even without extension."""
    pdf_path = storage.save_file(project_id=1, filename="doc.bin", content=b"%PDF-1.7 test")
    ifc_path = storage.save_file(
        project_id=1,
        filename="model.bin",
        content="ISO-10303-21;\nHEADER;\nENDSEC;\n".encode("utf-8"),
    )
    csv_path = storage.save_file(project_id=1, filename="data.bin", content=b"col1,col2\n1,2\n")

    assert storage.detect_file_type(pdf_path) == SourceType.PDF
    assert storage.detect_file_type(ifc_path) == SourceType.IFC
    assert storage.detect_file_type(csv_path) == SourceType.UNKNOWN


def test_detect_file_type_by_extension_and_validation(project_root: Path) -> None:
    """Extension fallback and filename validation should behave as expected."""
    faux_ifc = storage.save_file(project_id=8, filename="modele.ifc", content=b"not-step")
    assert storage.detect_file_type(faux_ifc) == SourceType.IFC

    with pytest.raises(ValueError):
        storage.save_file(project_id=8, filename="../escape.pdf", content=b"payload")


def test_detect_file_type_unknown_returns_unknown(project_root: Path) -> None:
    """Unknown file content should map to SourceType.UNKNOWN instead of raising."""
    unknown_path = storage.save_file(project_id=9, filename="blob.bin", content=b"\x00\x01\x02\x03")
    assert storage.detect_file_type(unknown_path) == SourceType.UNKNOWN


def test_delete_file_missing_is_noop(project_root: Path) -> None:
    """Deleting a missing file should be a no-op."""
    storage.delete_file(project_id=77, filename="missing.pdf")
    assert storage.list_files(project_id=77) == []


def test_delete_project_removes_project_tree(project_root: Path) -> None:
    """Deleting a project should recursively remove all its stored files."""
    saved = storage.save_file(project_id=55, filename="data.csv", content=b"a,b\n1,2\n")
    assert saved.exists()

    storage.delete_project(project_id=55)
    assert not (project_root / "55").exists()
