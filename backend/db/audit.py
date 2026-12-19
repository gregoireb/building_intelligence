"""Append-only audit log (`audit_events`, ADR 0002, plan step 18).

Call `record_event` inside the `tenant_tx` of the write it documents, so the event commits (or
rolls back) with it. `tenant_id` and `user_id` default to the transaction's tenant and user.
The runtime role can only INSERT and SELECT; a trigger refuses UPDATE/DELETE for everyone.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from backend.core.log_config import request_id_var
from backend.db.database import Connection


def record_event(
    conn: Connection,
    action: str,
    resource: str,
    *,
    outcome: str = "allowed",
    details: dict[str, Any] | None = None,
) -> None:
    """Append one audit event for the current tenant and user (inside `tenant_tx`)."""
    request_id = request_id_var.get()
    conn.execute(
        """
        INSERT INTO audit_events (action, resource, outcome, request_id, details)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (action, resource, outcome, None if request_id == "-" else request_id, Jsonb(details or {})),
    )


def list_events(
    conn: Connection,
    *,
    limit: int = 100,
    before_id: int | None = None,
    action: str | None = None,
    user_id: UUID | None = None,
    outcome: str | None = None,
) -> list[dict[str, Any]]:
    """The current tenant's events, newest first (by `id`, which follows insertion order).

    Keyset page of `limit` rows (the API checks it against PAGINATION_MAX_LIMIT); `before_id`:
    the smallest id already seen.
    """
    conditions, params = ["TRUE"], []
    if before_id is not None:
        conditions.append("e.id < %s")
        params.append(before_id)
    if action:
        conditions.append("e.action = %s")
        params.append(action)
    if user_id is not None:
        conditions.append("e.user_id = %s")
        params.append(user_id)
    if outcome:
        conditions.append("e.outcome = %s")
        params.append(outcome)
    params.append(max(1, int(limit)))
    # Profile only for users who are (still) members of this tenant: users are shared.
    return conn.execute(
        f"""
        SELECT e.id, e.user_id, u.email, e.action, e.resource, e.outcome, e.at, e.request_id, e.details
        FROM audit_events e
        LEFT JOIN tenant_memberships m ON m.tenant_id = e.tenant_id AND m.user_id = e.user_id
        LEFT JOIN users u ON u.id = m.user_id
        WHERE {" AND ".join(conditions)}
        ORDER BY e.id DESC
        LIMIT %s
        """,
        params,
    ).fetchall()


# --------------------------------------------------------------------------- retention (core/0016)


def get_retention_setting(conn: Connection) -> dict[str, Any] | None:
    """The current tenant's explicit retention row (`retention_days`, `updated_by`, `updated_at`)."""
    return conn.execute(
        "SELECT retention_days, updated_by, updated_at FROM tenant_audit_settings"
    ).fetchone()


def set_retention_setting(conn: Connection, retention_days: int | None) -> dict[str, Any] | None:
    """Set the current tenant's retention; None removes it (back to the deployment default)."""
    if retention_days is None:
        conn.execute("DELETE FROM tenant_audit_settings")
        return None
    return conn.execute(
        """
        INSERT INTO tenant_audit_settings (retention_days) VALUES (%s)
        ON CONFLICT (tenant_id) DO UPDATE
            SET retention_days = EXCLUDED.retention_days,
                updated_by = app_current_user(),
                updated_at = now()
        RETURNING retention_days, updated_by, updated_at
        """,
        (retention_days,),
    ).fetchone()


def purge_expired(conn: Connection, default_days: int) -> dict[str, Any]:
    """Delete the current tenant's events older than its retention (`audit_events_purge`).

    The database picks the cutoff (the tenant's setting, else `default_days`, never under 7
    days) and appends an `audit.purge` event when something was deleted. Returns `deleted`,
    `retention_days` and `cutoff`.
    """
    return conn.execute(
        "SELECT deleted, retention_days, cutoff FROM audit_events_purge(%s)", (default_days,)
    ).fetchone()


def purge_expired_all_tenants(conn: Connection, default_days: int) -> dict[str, Any]:
    """`purge_expired` for every tenant (`audit_events_purge_all`, owner side): totals only,
    `tenant_count` and `deleted_count` (the runtime role cannot list the tenant registry)."""
    return conn.execute(
        "SELECT tenant_count, deleted_count FROM audit_events_purge_all(%s)", (default_days,)
    ).fetchone()


# --------------------------------------------------------------------------- export


def export_page(
    conn: Connection,
    *,
    after_id: int,
    max_id: int,
    since: datetime | None = None,
    until: datetime | None = None,
    actions: list[str] | None = None,
    outcome: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """One page of the current tenant's events for an export, oldest first (keyset on `id`).

    `max_id` freezes the export at the events that existed when it started; `since` is
    inclusive and `until` exclusive.
    """
    conditions, params = ["e.id > %s", "e.id <= %s"], [after_id, max_id]
    if since is not None:
        conditions.append("e.at >= %s")
        params.append(since)
    if until is not None:
        conditions.append("e.at < %s")
        params.append(until)
    if actions:
        conditions.append("e.action = ANY(%s)")
        params.append(list(actions))
    if outcome:
        conditions.append("e.outcome = %s")
        params.append(outcome)
    params.append(max(1, int(limit)))
    return conn.execute(
        f"""
        SELECT e.id, e.at, e.user_id, u.email, e.action, e.resource, e.outcome, e.request_id, e.details
        FROM audit_events e
        LEFT JOIN tenant_memberships m ON m.tenant_id = e.tenant_id AND m.user_id = e.user_id
        LEFT JOIN users u ON u.id = m.user_id
        WHERE {" AND ".join(conditions)}
        ORDER BY e.id
        LIMIT %s
        """,
        params,
    ).fetchall()


def max_event_id(conn: Connection) -> int:
    """The current tenant's newest event id (0 when the log is empty)."""
    return int(conn.execute("SELECT coalesce(max(id), 0) AS id FROM audit_events").fetchone()["id"])
