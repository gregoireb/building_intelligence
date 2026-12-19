"""WebAuthn credentials of local accounts in the database (core/0017).

Every helper calls one `local_auth_webauthn_*` SECURITY DEFINER function: the runtime role has
no privilege on `local_webauthn_credentials`.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from backend.db.database import Connection


def add(
    conn: Connection,
    user_id: UUID,
    *,
    credential_id: bytes,
    public_key: bytes,
    sign_count: int,
    transports: list[str],
    name: str,
    backed_up: bool,
) -> UUID | None:
    """The new row id; None when the credential id is already registered."""
    row = conn.execute(
        "SELECT local_auth_webauthn_add(%s, %s, %s, %s, %s, %s, %s) AS id",
        (user_id, credential_id, public_key, sign_count, transports, name, backed_up),
    ).fetchone()
    return row["id"] if row else None


def list_for_user(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    return conn.execute("SELECT * FROM local_auth_webauthn_list(%s)", (user_id,)).fetchall()


def get(conn: Connection, user_id: UUID, credential_id: bytes) -> dict[str, Any] | None:
    return conn.execute(
        "SELECT * FROM local_auth_webauthn_get(%s, %s)", (user_id, credential_id)
    ).fetchone()


def record_use(conn: Connection, row_id: UUID, *, sign_count: int, backed_up: bool) -> bool:
    return bool(
        conn.execute(
            "SELECT local_auth_webauthn_use(%s, %s, %s) AS ok", (row_id, sign_count, backed_up)
        ).fetchone()["ok"]
    )


def delete(conn: Connection, user_id: UUID, row_id: UUID) -> bool:
    return bool(
        conn.execute("SELECT local_auth_webauthn_delete(%s, %s) AS ok", (user_id, row_id)).fetchone()["ok"]
    )


def delete_all(conn: Connection, user_id: UUID) -> int:
    return int(
        conn.execute("SELECT local_auth_webauthn_delete_all(%s) AS n", (user_id,)).fetchone()["n"]
    )
