"""Email retry queue in the database (core/0017).

Like `backend.db.auth_sessions`, every helper calls one `local_auth_email_*` SECURITY DEFINER
function: the runtime role has no privilege on `local_email_outbox`. Payloads arrive already
encrypted (`backend.core.email_queue`).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from backend.db.database import Connection


def enqueue(
    conn: Connection,
    email_id: UUID,
    *,
    kind: str,
    payload: str,
    retry_in_seconds: int,
    expires_at: datetime,
    error: str,
) -> None:
    conn.execute(
        "SELECT local_auth_email_enqueue(%s, %s, %s, %s, %s, %s)",
        (email_id, kind, payload, timedelta(seconds=retry_in_seconds), expires_at, error),
    )


def due(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return conn.execute("SELECT * FROM local_auth_email_due(%s)", (limit,)).fetchall()


def done(conn: Connection, email_id: UUID) -> None:
    conn.execute("SELECT local_auth_email_done(%s)", (email_id,))


def retry_later(conn: Connection, email_id: UUID, *, retry_in_seconds: int, error: str) -> None:
    conn.execute(
        "SELECT local_auth_email_retry_later(%s, %s, %s)",
        (email_id, timedelta(seconds=retry_in_seconds), error),
    )


def purge(conn: Connection) -> int:
    """Delete expired emails; returns how many."""
    return int(conn.execute("SELECT local_auth_email_purge() AS n").fetchone()["n"])
