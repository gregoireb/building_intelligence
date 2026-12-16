"""Unit tests for tenant-scoped file storage helpers (ADR 0001, plan step 9)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from backend.core import storage
from backend.core.config import settings
from backend.core.types import SourceType

TENANT_A = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
TENANT_B = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


@pytest.fixture()
def root() -> Path:
    return Path(settings.STORAGE_ROOT)


def test_save_get_list_delete_roundtrip(root: Path) -> None:
    """Saving, listing, getting, and deleting a file should work end-to-end."""
    key, saved_path = storage.save_file(TENANT_A, 12, 40, "rapport_2022.pdf", b"hello")
    expected_path = root / "tenants" / str(TENANT_A) / "projects" / "12" / "files" / "40_rapport_2022.pdf"

    assert key == f"tenants/{TENANT_A}/projects/12/files/40_rapport_2022.pdf"
    assert saved_path == expected_path.resolve()
    assert saved_path.read_bytes() == b"hello"
    assert storage.list_files(TENANT_A, 12) == [expected_path]
    assert storage.get_file_path(TENANT_A, key) == expected_path.resolve()

    storage.delete_file(TENANT_A, key)
    assert storage.list_files(TENANT_A, 12) == []
    with pytest.raises(FileNotFoundError):
        storage.get_file_path(TENANT_A, key)


def test_save_file_requires_bytes(root: Path) -> None:
    with pytest.raises(TypeError, match="content must be bytes"):
        storage.save_file(TENANT_A, 12, 1, "report.txt", "hello")  # type: ignore[arg-type]


def test_detect_file_type_by_magic_bytes(root: Path) -> None:
    """Magic byte detection should identify PDF and IFC even without extension."""
    _, pdf_path = storage.save_file(TENANT_A, 1, 1, "doc.bin", b"%PDF-1.7 test")
    _, ifc_path = storage.save_file(TENANT_A, 1, 2, "model.bin", b"ISO-10303-21;\nHEADER;\nENDSEC;\n")
    _, csv_path = storage.save_file(TENANT_A, 1, 3, "data.bin", b"col1,col2\n1,2\n")

    assert storage.detect_file_type(pdf_path) == SourceType.PDF
    assert storage.detect_file_type(ifc_path) == SourceType.IFC
    assert storage.detect_file_type(csv_path) == SourceType.UNKNOWN


def test_detect_file_type_by_extension_and_validation(root: Path) -> None:
    _, faux_ifc = storage.save_file(TENANT_A, 8, 1, "modele.ifc", b"not-step")
    assert storage.detect_file_type(faux_ifc) == SourceType.IFC

    with pytest.raises(ValueError):
        storage.save_file(TENANT_A, 8, 2, "../escape.pdf", b"payload")


def test_delete_file_missing_is_noop(root: Path) -> None:
    storage.delete_file(TENANT_A, f"tenants/{TENANT_A}/projects/77/files/1_missing.pdf")
    assert storage.list_files(TENANT_A, 77) == []


def test_delete_project_removes_only_that_project_of_that_tenant(root: Path) -> None:
    _, kept_other_project = storage.save_file(TENANT_A, 56, 2, "b.pdf", b"b")
    _, kept_other_tenant = storage.save_file(TENANT_B, 55, 3, "c.pdf", b"c")
    storage.save_file(TENANT_A, 55, 1, "a.pdf", b"a")
    legacy = root / "projects" / "55" / "files"
    legacy.mkdir(parents=True)
    (legacy / "old.pdf").write_bytes(b"old")

    storage.delete_project(TENANT_A, 55)

    assert not (root / "tenants" / str(TENANT_A) / "projects" / "55").exists()
    assert not legacy.parent.exists()
    assert kept_other_project.exists() and kept_other_tenant.exists()


@pytest.mark.parametrize(
    "key",
    [
        f"tenants/{TENANT_B}/projects/1/files/1_a.pdf",  # another tenant's key
        f"/tenants/{TENANT_A}/projects/1/files/1_a.pdf",  # absolute
        f"tenants/{TENANT_A}/projects/1/files/../../../{TENANT_B}/projects/1/files/1_a.pdf",
        f"tenants/{TENANT_A}/../{TENANT_B}/projects/1/files/1_a.pdf",
        f"tenants/{TENANT_A}/projects/1/./files/1_a.pdf",
        f"tenants/{TENANT_A}\\..\\{TENANT_B}/x.pdf",
        f"tenants/{TENANT_A}//etc/passwd",
        f"tenants/{TENANT_A}/",
        "projects/1/files/a.pdf",
        "",
    ],
)
def test_storage_keys_are_confined_to_their_tenant(root: Path, key: str) -> None:
    with pytest.raises(storage.StoragePathError):
        storage.resolve_storage_key(TENANT_A, key)
    with pytest.raises(storage.StoragePathError):
        storage.delete_file(TENANT_A, key)


def test_symlink_out_of_the_tenant_root_is_refused(root: Path) -> None:
    _, other = storage.save_file(TENANT_B, 1, 1, "secret.pdf", b"secret")
    files_dir = storage.project_files_dir(TENANT_A, 1)
    files_dir.mkdir(parents=True)
    os.symlink(other, files_dir / "2_link.pdf")

    with pytest.raises(storage.StoragePathError):
        storage.get_file_path(TENANT_A, f"tenants/{TENANT_A}/projects/1/files/2_link.pdf")


@pytest.mark.parametrize("tenant_id", ["../x", "not-a-uuid", "", f"{TENANT_A}/.."])
def test_tenant_ids_must_be_uuids(root: Path, tenant_id: str) -> None:
    with pytest.raises(storage.StoragePathError):
        storage.tenant_root(tenant_id)


def test_legacy_paths_are_confined_to_the_legacy_project_dir(root: Path) -> None:
    legacy = storage.legacy_file_path(5, "/app/data/projects/5/files/report.pdf")
    assert legacy == (root / "projects" / "5" / "files" / "report.pdf").resolve()
    with pytest.raises(ValueError):
        storage.legacy_file_path(5, "/app/data/projects/5/files/..")
