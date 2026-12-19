"""Append-only audit log (`audit_events`, ADR 0002, plan step 18).

Call `record_event` inside the `tenant_tx` of the write it documents, so the event commits (or
rolls back) with it. `tenant_id` and `user_id` default to the transaction's tenant and user.
The runtime role can only INSERT and SELECT; a trigger refuses UPDATE/DELETE for everyone.
"""

from __future__ import annotations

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
