"""Audit log retention CLI (ADR 0002; migration core/0016).

From the repository root (or `backend/` with `PYTHONPATH=..`):

    python -m backend.audit_maintenance purge

Deletes, for every tenant, the audit events older than the tenant's retention (its setting, or
AUDIT_RETENTION_DEFAULT_DAYS); each purge that removed events appends an `audit.purge` event.
Safe to schedule (cron, Kubernetes CronJob) next to API replicas running the periodic purge
(AUDIT_PURGE_INTERVAL_SECONDS): an advisory lock lets one run at a time. The runtime role
(DATABASE_URL) is enough: deletion goes through the `audit_events_purge` database function.
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from backend.core import audit_retention


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.audit_maintenance", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--database-url", help="Connection string (default: DATABASE_URL).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("purge", help="Delete audit events older than each tenant's retention.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        results = audit_retention.purge(args.database_url)
    except psycopg.Error as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    if results is None:
        print("Skipped: another audit purge is running.")
        return 0
    for result in results:
        print(f"{result.slug}: {result.deleted} event(s) deleted (retention {result.retention_days} days).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
