"""Local-account sessions and housekeeping in the database (core/0010).

Like `backend.db.local_accounts`, every helper calls one `local_auth_*` SECURITY DEFINER
function: the runtime role has no privilege on the session tables. Invitations are tenant-owned
and purged per tenant inside `tenant_tx`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from backend.db.database import Connection
from backend.db.keyset import keyset_condition, limit_clause


def set_session_client(
    conn: Connection, session_id: UUID, *, user_agent: str | None, ip_prefix: str | None
) -> None:
    """Record the client (User-Agent, truncated IP prefix) of an open session."""
    conn.execute(
        "SELECT local_auth_set_session_client(%s, %s, %s)", (session_id, user_agent, ip_prefix)
    )


def session_client_seen(
    conn: Connection, user_id: UUID, session_id: UUID, *, user_agent: str | None, ip_prefix: str | None
) -> str:
    """`first` (no other session), `known` (another session had this client) or `new`."""
    return str(
        conn.execute(
            "SELECT local_auth_session_client_seen(%s, %s, %s, %s) AS seen",
            (user_id, session_id, user_agent, ip_prefix),
        ).fetchone()["seen"]
    )


def list_sessions(
    conn: Connection, user_id: UUID, *, limit: int | None = None, after: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    """Open sessions of a user, newest first (`created_at`, `id`; no token material).

    `limit` / `after`: keyset page, rows after the `(created_at, id)` key `after`.
    """
    keyset, keyset_params = keyset_condition(("created_at", "id"), after, descending=True)
    limit_sql, limit_params = limit_clause(limit)
    return conn.execute(
        f"SELECT * FROM local_auth_list_sessions(%s) WHERE {keyset} ORDER BY created_at DESC, id DESC {limit_sql}",
        [user_id, *keyset_params, *limit_params],
    ).fetchall()


def revoke_session(conn: Connection, user_id: UUID, session_id: UUID, *, reason: str) -> bool:
    """Revoke one open session of `user_id`; False when unknown, someone else's or already ended."""
    return bool(
        conn.execute(
            "SELECT local_auth_revoke_user_session(%s, %s, %s) AS revoked",
            (user_id, session_id, reason),
        ).fetchone()["revoked"]
    )


def revoke_other_sessions(
    conn: Connection, user_id: UUID, keep: UUID | None, *, reason: str
) -> int:
    """Revoke every open session of `user_id` except `keep` (None: all); returns the count."""
    return int(
        conn.execute(
            "SELECT local_auth_revoke_other_sessions(%s, %s, %s) AS n", (user_id, keep, reason)
        ).fetchone()["n"]
    )


@dataclass(frozen=True)
class PurgeCounts:
    sessions: int = 0
    refresh_tokens: int = 0
    reset_tokens: int = 0
    invitations: int = 0
    emails: int = 0  # expired emails of the retry queue (core/0017)

    def total(self) -> int:
        return self.sessions + self.refresh_tokens + self.reset_tokens + self.invitations + self.emails


def purge_credentials(conn: Connection, retention_seconds: int) -> PurgeCounts:
    """Delete dead sessions, rotated refresh tokens and reset tokens older than the retention."""
    row = conn.execute(
        "SELECT * FROM local_auth_purge(%s)", (timedelta(seconds=max(0, retention_seconds)),)
    ).fetchone()
    return PurgeCounts(
        sessions=int(row["purged_sessions"]),
        refresh_tokens=int(row["purged_refresh_tokens"]),
        reset_tokens=int(row["purged_reset_tokens"]),
    )


def purge_all_invitations(conn: Connection, retention_seconds: int) -> int:
    """Delete accepted, revoked or expired invitations older than the retention in every tenant
    (`local_auth_purge_invitations`, outside `tenant_tx`)."""
    row = conn.execute(
        "SELECT local_auth_purge_invitations(%s) AS n", (timedelta(seconds=max(0, retention_seconds)),)
    ).fetchone()
    return int(row["n"])


def purge_invitations(conn: Connection, retention_seconds: int) -> int:
    """Delete the current tenant's accepted, revoked or expired invitations older than the
    retention (inside `tenant_tx`)."""
    cursor = conn.execute(
        """
        DELETE FROM tenant_invitations
        WHERE accepted_at < now() - %(r)s OR revoked_at < now() - %(r)s OR expires_at < now() - %(r)s
        """,
        {"r": timedelta(seconds=max(0, retention_seconds))},
    )
    return cursor.rowcount
