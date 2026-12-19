"""Audit log retention and export (ADR 0002; migration core/0016).

Retention: each tenant keeps its audit events `AUDIT_RETENTION_DEFAULT_DAYS`, or the value a
tenant admin chose within [`AUDIT_RETENTION_MIN_DAYS`, `AUDIT_RETENTION_MAX_DAYS`]. `purge()`
runs `audit_events_purge` for every tenant: the database picks the cutoff (never under 7 days),
deletes older events and appends an `audit.purge` event. It runs from the CLI
(`python -m backend.audit_maintenance purge`) and, when AUDIT_PURGE_INTERVAL_SECONDS > 0,
periodically inside the API. A session advisory lock lets one run at a time across replicas.

Export: `export_stream()` yields the tenant's events as CSV or JSON Lines in short keyset-paged
transactions (no transaction is held while the client reads), frozen at the newest event that
existed when the export started. The SHA-256 of the exported bytes and the row count are
recorded in a closing `audit.export` event, so a file can later be checked against the log.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from backend.core.config import settings
from backend.db import audit
from backend.db.database import get_connection, iso_timestamp, json_value
from backend.db.tenancy import TenantContext, tenant_tx

logger = logging.getLogger(__name__)

# Arbitrary constant identifying the audit purge lock ("BI_AUDIT" in ASCII).
AUDIT_PURGE_LOCK_KEY = 0x42495F4155444954
EXPORT_PAGE_SIZE = 1000
EXPORT_COLUMNS = ("id", "at", "user_id", "email", "action", "resource", "outcome", "request_id", "details")
# Spreadsheet formula prefixes neutralized in CSV cells (CSV injection).
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class RetentionOutOfBoundsError(ValueError):
    """The requested retention is outside the configured bounds."""


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    retention_days: int
    is_default: bool
    updated_by: UUID | None
    updated_at: datetime | None


def validate_retention_days(days: int) -> int:
    """Check `days` against AUDIT_RETENTION_MIN_DAYS..AUDIT_RETENTION_MAX_DAYS."""
    low, high = settings.AUDIT_RETENTION_MIN_DAYS, settings.AUDIT_RETENTION_MAX_DAYS
    if not low <= days <= high:
        msg = f"retention_days must be between {low} and {high}."
        raise RetentionOutOfBoundsError(msg)
    return days


def current_policy(conn: Any) -> RetentionPolicy:
    """The transaction tenant's effective retention (inside `tenant_tx`)."""
    row = audit.get_retention_setting(conn)
    if row is None:
        return RetentionPolicy(settings.AUDIT_RETENTION_DEFAULT_DAYS, True, None, None)
    return RetentionPolicy(int(row["retention_days"]), False, row["updated_by"], row["updated_at"])


# --------------------------------------------------------------------------- purge


@dataclass(frozen=True, slots=True)
class TenantPurge:
    slug: str
    deleted: int
    retention_days: int


def _purge_locked(conn: Any) -> list[TenantPurge]:
    results = []
    for tenant in conn.execute("SELECT id, slug FROM tenants ORDER BY slug").fetchall():
        with tenant_tx(conn, TenantContext(tenant_id=tenant["id"], slug=str(tenant["slug"]))):
            row = audit.purge_expired(conn, settings.AUDIT_RETENTION_DEFAULT_DAYS)
        results.append(TenantPurge(str(tenant["slug"]), int(row["deleted"]), int(row["retention_days"])))
    return results


def purge(database_url: str | None = None) -> list[TenantPurge] | None:
    """Purge every tenant's expired audit events; None when another process holds the lock."""
    with get_connection(database_url) as conn:
        locked = conn.execute(
            "SELECT pg_try_advisory_lock(%s) AS ok", (AUDIT_PURGE_LOCK_KEY,)
        ).fetchone()["ok"]
        if not locked:
            logger.info("Audit purge skipped: another process is running it.")
            return None
        try:
            results = _purge_locked(conn)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (AUDIT_PURGE_LOCK_KEY,))
    deleted = sum(r.deleted for r in results)
    logger.info("Audit purge: %d event(s) deleted across %d tenant(s).", deleted, len(results))
    return results


# --------------------------------------------------------------------------- export


@dataclass(frozen=True, slots=True)
class ExportFilters:
    since: datetime | None = None
    until: datetime | None = None
    actions: tuple[str, ...] = ()
    outcome: str | None = None

    def as_details(self) -> dict[str, Any]:
        return {
            "since": self.since.isoformat() if self.since else None,
            "until": self.until.isoformat() if self.until else None,
            "actions": list(self.actions),
            "outcome": self.outcome,
        }


def _record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "at": iso_timestamp(row["at"]),
        "user_id": str(row["user_id"]) if row["user_id"] else None,
        "email": row.get("email"),
        "action": row["action"],
        "resource": row["resource"],
        "outcome": row["outcome"],
        "request_id": row.get("request_id"),
        "details": json_value(row.get("details"), {}),
    }


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    text = json.dumps(value, sort_keys=True, separators=(",", ":")) if isinstance(value, dict) else str(value)
    return f"'{text}" if text.startswith(_FORMULA_PREFIXES) else text


def _csv_line(values: list[Any]) -> bytes:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow(values)
    return buffer.getvalue().encode("utf-8")


def _encode(record: dict[str, Any], fmt: str) -> bytes:
    if fmt == "jsonl":
        return (json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    return _csv_line([_csv_cell(record[column]) for column in EXPORT_COLUMNS])


def start_export(conn: Any, tenant: TenantContext, fmt: str, filters: ExportFilters, export_id: str) -> int:
    """Record the start of an export (in the caller's request) and return its upper event id."""
    with tenant_tx(conn, tenant):
        max_id = audit.max_event_id(conn)
        audit.record_event(
            conn,
            "audit.export",
            "audit_events",
            details={"phase": "started", "export_id": export_id, "format": fmt, "filters": filters.as_details()},
        )
    return max_id


def export_stream(
    tenant: TenantContext, fmt: str, filters: ExportFilters, export_id: str, max_id: int
) -> Iterator[bytes]:
    """Yield the export, then record its row count and SHA-256 in a closing `audit.export` event.

    Uses its own connection: the request's connection is released before the body streams.
    Each page is read in its own short read-only transaction.
    """
    digest, rows, completed = hashlib.sha256(), 0, False
    with get_connection() as conn:
        try:
            if fmt == "csv":
                header = _csv_line(list(EXPORT_COLUMNS))
                digest.update(header)
                yield header
            after_id = 0
            while True:
                with tenant_tx(conn, tenant, read_only=True):
                    page = audit.export_page(
                        conn,
                        after_id=after_id,
                        max_id=max_id,
                        since=filters.since,
                        until=filters.until,
                        actions=list(filters.actions),
                        outcome=filters.outcome,
                        limit=EXPORT_PAGE_SIZE,
                    )
                if not page:
                    break
                chunk = b"".join(_encode(_record(row), fmt) for row in page)
                digest.update(chunk)
                rows += len(page)
                after_id = int(page[-1]["id"])
                yield chunk
            completed = True
        finally:
            details = {
                "phase": "completed" if completed else "interrupted",
                "export_id": export_id,
                "format": fmt,
                "rows": rows,
                "sha256": digest.hexdigest() if completed else None,
            }
            try:
                with tenant_tx(conn, tenant):
                    audit.record_event(conn, "audit.export", "audit_events", details=details)
            except Exception:  # noqa: BLE001 - the export itself was already recorded at start
                logger.exception("Could not record the end of audit export %s.", export_id)
