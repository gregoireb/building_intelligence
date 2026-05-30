"""Unit tests for local project file storage helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core import storage
from backend.core.storage import SourceType


@pytest.fixture()
def project_root(tmp_path: Path, monkeypatch):
    """Redirect project storage to an isolated temporary directory."""
    root = tmp_path / "projects"
    monkeypatch.setattr(storage.settings, "PROJECT_FILES_DIR", root)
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
    assert storage.detect_file_type(csv_path) == SourceType.CSV


def test_detect_file_type_by_extension_and_validation(project_root: Path) -> None:
    """Extension fallback and filename validation should behave as expected."""
    faux_ifc = storage.save_file(project_id=8, filename="modele.ifc", content=b"not-step")
    assert storage.detect_file_type(faux_ifc) == SourceType.IFC

    with pytest.raises(ValueError):
        storage.save_file(project_id=8, filename="../escape.pdf", content=b"payload")

