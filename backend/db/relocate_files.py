"""One-off move of stored files to the tenant-scoped layout (ADR 0001, plan step 9).

Before tenancy, uploads were stored as `<STORAGE_ROOT>/projects/<project id>/files/<name>` and
`files.file_path` held their absolute path. This script moves each such file to

    <STORAGE_ROOT>/tenants/<tenant id>/projects/<project id>/files/<file id>_<name>

and fills `files.storage_key`. `file_path` is left untouched (read-only, dropped in a later
release). Idempotent: rows that already have a `storage_key` are skipped, so it can be re-run.

It runs tenant by tenant inside `tenant_tx` (declared as a job: every project of the tenant), so it
works under row-level security. It lists every tenant, which only the owner role (default:
DATABASE_MIGRATION_URL) or a superuser can do since migration core/0015: the app role is refused.
From the repository root:

    python -m backend.db.relocate_files --dry-run
    python -m backend.db.relocate_files

Run it once after `python -m backend.db.migrate upgrade`, with the files volume mounted (in
Docker: `docker compose exec backend python -m backend.db.relocate_files`).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import dataclass, field

import psycopg

from backend.core.config import settings
from backend.core.storage import (
    StoragePathError,
    build_storage_key,
    legacy_file_path,
    legacy_project_files_dir,
    resolve_storage_key,
)
from backend.db.database import Connection, get_connection
from backend.db.tenancy import TenantContext, tenant_tx

logger = logging.getLogger(__name__)


@dataclass
class RelocationReport:
    moved: list[str] = field(default_factory=list)
    already_moved: list[str] = field(default_factory=list)  # target exists, row updated
    missing: list[str] = field(default_factory=list)  # no file on disk: row left as is
    invalid: list[str] = field(default_factory=list)  # unusable file_path


def relocate_files(conn: Connection, *, dry_run: bool = False) -> RelocationReport:
    """Move legacy files of every tenant and set their `storage_key`."""
    report = RelocationReport()
    if conn.execute("SELECT row_security_active('tenants') AS rls").fetchone()["rls"]:
        msg = "relocate_files lists every tenant: run it with the owner role (DATABASE_MIGRATION_URL)."
        raise PermissionError(msg)
    tenants = conn.execute("SELECT id, slug FROM tenants ORDER BY slug").fetchall()
    for tenant_row in tenants:
        tenant = TenantContext(tenant_id=tenant_row["id"], slug=str(tenant_row["slug"])).for_job("relocate_files")
        with tenant_tx(conn, tenant):
            rows = conn.execute(
                """
                SELECT id, project_id, filename, file_path
                FROM files
                WHERE storage_key IS NULL AND file_path IS NOT NULL
                ORDER BY id
                FOR UPDATE
                """
            ).fetchall()
            touched_projects: set[int] = set()
            for row in rows:
                label = f"{tenant.slug}/file:{row['id']}"
                try:
                    source = legacy_file_path(row["project_id"], str(row["file_path"]))
                    storage_key = build_storage_key(tenant.tenant_id, row["project_id"], row["id"], source.name)
                    target = resolve_storage_key(tenant.tenant_id, storage_key)
                except (StoragePathError, ValueError) as exc:
                    report.invalid.append(f"{label}: {exc}")
                    continue
                if target.exists():
                    report.already_moved.append(label)
                elif source.is_file():
                    report.moved.append(f"{label}: {source} -> {storage_key}")
                    if not dry_run:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(source, target)
                else:
                    report.missing.append(f"{label}: {source}")
                    continue
                touched_projects.add(int(row["project_id"]))
                if not dry_run:
                    conn.execute("UPDATE files SET storage_key = %s WHERE id = %s", (storage_key, row["id"]))
        if not dry_run:
            for project_id in touched_projects:
                _remove_empty_legacy_dirs(project_id)
    return report


def _remove_empty_legacy_dirs(project_id: int) -> None:
    files_dir = legacy_project_files_dir(project_id)
    for directory in (files_dir, files_dir.parent):
        try:
            directory.rmdir()  # only succeeds when empty
        except OSError:
            return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.db.relocate_files", description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="Report what would move; change nothing.")
    parser.add_argument("--database-url", help="Default: DATABASE_MIGRATION_URL, then DATABASE_URL.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        with get_connection(args.database_url or settings.migration_database_url) as conn:
            report = relocate_files(conn, dry_run=args.dry_run)
    except (psycopg.Error, PermissionError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    prefix = "would move" if args.dry_run else "moved"
    for line in report.moved:
        print(f"{prefix:<14}{line}")
    for line in report.already_moved:
        print(f"{'already moved':<14}{line}")
    for line in report.missing:
        print(f"{'missing':<14}{line}")
    for line in report.invalid:
        print(f"{'invalid':<14}{line}")
    print(
        f"{len(report.moved)} {prefix}, {len(report.already_moved)} already moved, "
        f"{len(report.missing)} missing, {len(report.invalid)} invalid (storage root: {settings.STORAGE_ROOT})."
    )
    return 0 if not report.invalid else 1


if __name__ == "__main__":
    raise SystemExit(main())
