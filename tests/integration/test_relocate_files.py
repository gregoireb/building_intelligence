"""One-off move of legacy uploads into the tenant-scoped layout (plan step 9)."""

from __future__ import annotations

from pathlib import Path

import psycopg

from backend.core.config import settings
from backend.db.database import create_file, create_project, get_connection, get_file
from backend.db.relocate_files import main as relocate_main
from backend.db.relocate_files import relocate_files
from backend.db.tenancy import TenantContext, tenant_tx


def test_legacy_files_are_moved_and_rows_updated(
    connection: psycopg.Connection, default_tenant: TenantContext, database_url: str, capsys, empty_database
) -> None:  # noqa: ANN001
    root = Path(settings.STORAGE_ROOT)
    with tenant_tx(connection, default_tenant):
        project = create_project(connection, name="Legacy")
        legacy_dir = root / "projects" / str(project) / "files"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "report.pdf").write_bytes(b"%PDF-1.4 old")
        # file_path as stored by older versions (absolute, possibly from another host path).
        moved = create_file(
            connection, project, "report.pdf", "pdf", file_path=f"/app/data/projects/{project}/files/report.pdf"
        )
        missing = create_file(connection, project, "gone.pdf", "pdf", file_path=str(legacy_dir / "gone.pdf"))
        invalid = create_file(connection, project, "bad", "pdf", file_path=f"/app/data/projects/{project}/files/..")

    # The app role cannot list the tenants (core/0015): refused.
    assert relocate_main(["--dry-run", "--database-url", database_url]) == 1
    assert "owner role" in capsys.readouterr().err
    # Dry run (owner role, the default) changes nothing.
    assert relocate_main(["--dry-run", "--database-url", empty_database.owner_url]) == 1  # 1: an invalid row
    assert (legacy_dir / "report.pdf").exists()

    owner = get_connection(empty_database.owner_url)
    report = relocate_files(owner)
    assert len(report.moved) == 1 and len(report.missing) == 1 and len(report.invalid) == 1

    expected_key = f"tenants/{default_tenant.tenant_id}/projects/{project}/files/{moved}_report.pdf"
    with tenant_tx(connection, default_tenant):
        assert get_file(connection, project, moved)["storage_key"] == expected_key
        assert get_file(connection, project, missing)["storage_key"] is None
        assert get_file(connection, project, invalid)["storage_key"] is None
    assert (root / expected_key).read_bytes() == b"%PDF-1.4 old"
    assert not (legacy_dir / "report.pdf").exists()

    # Idempotent: a second run moves nothing more.
    again = relocate_files(owner)
    owner.close()
    assert again.moved == [] and again.already_moved == []
    capsys.readouterr()
