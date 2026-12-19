"""Local accounts in the database: credentials, sessions, reset tokens, invitations (core/0008).

Credentials, refresh token families, refresh tokens and reset tokens live in shared tables the
runtime role cannot read or write: every helper here calls one `local_auth_*` SECURITY DEFINER
function, which touches one user's rows. Tokens are passed as SHA-256 hashes
(`backend.core.local_tokens.token_hash`), never in clear.

Invitations are tenant-owned (`tenant_invitations`, RLS forced): call those helpers inside
`tenant_tx`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from backend.core.rbac import TenantRole
from backend.db.database import Connection
from backend.db.keyset import keyset_condition, limit_clause

# --------------------------------------------------------------------------- credentials


@dataclass(frozen=True)
class Credential:
    user_id: UUID
    email: str
    password_hash: str
    failed_attempts: int
    locked_until: Any  # datetime | None
    user_status: str
    display_name: str | None

    @property
    def active(self) -> bool:
        return self.user_status == "active"


def normalize_email(email: str) -> str:
    """Emails are compared trimmed and lower-cased (the credential table stores them that way)."""
    return (email or "").strip().lower()


def _credential(row: dict[str, Any] | None) -> Credential | None:
    return Credential(**row) if row else None


def credential_by_email(conn: Connection, email: str) -> Credential | None:
    row = conn.execute("SELECT * FROM local_auth_credential_by_email(%s)", (normalize_email(email),)).fetchone()
    return _credential(row)


def credential_by_user(conn: Connection, user_id: UUID) -> Credential | None:
    row = conn.execute("SELECT * FROM local_auth_credential_by_user(%s)", (user_id,)).fetchone()
    return _credential(row)


def create_credential(conn: Connection, user_id: UUID, email: str, password_hash: str) -> None:
    conn.execute("SELECT local_auth_create_credential(%s, %s, %s)", (user_id, normalize_email(email), password_hash))


def register_failure(conn: Connection, user_id: UUID, *, max_attempts: int, lockout_seconds: int) -> Any:
    """Count one failed attempt; returns the lock end when the account is (now) locked."""
    return conn.execute(
        "SELECT local_auth_register_failure(%s, %s, %s) AS locked_until",
        (user_id, max_attempts, timedelta(seconds=lockout_seconds)),
    ).fetchone()["locked_until"]


def register_success(conn: Connection, user_id: UUID, new_hash: str | None = None) -> None:
    conn.execute("SELECT local_auth_register_success(%s, %s)", (user_id, new_hash))


def set_password(conn: Connection, user_id: UUID, password_hash: str, *, reason: str) -> int:
    """Store a new hash, clear the lockout and revoke every session; returns sessions revoked."""
    return int(
        conn.execute(
            "SELECT local_auth_set_password(%s, %s, %s) AS revoked", (user_id, password_hash, reason)
        ).fetchone()["revoked"]
    )


# --------------------------------------------------------------------------- sessions


def open_session(conn: Connection, user_id: UUID, refresh_hash: bytes, *, token_ttl: int, session_ttl: int) -> UUID:
    """Create a refresh token family with its first token; returns the family (session) id."""
    return conn.execute(
        "SELECT local_auth_open_session(%s, %s, %s, %s) AS family_id",
        (user_id, refresh_hash, timedelta(seconds=token_ttl), timedelta(seconds=session_ttl)),
    ).fetchone()["family_id"]


@dataclass(frozen=True)
class Rotation:
    outcome: str  # rotated | reused | revoked | expired | unknown
    user_id: UUID | None
    family_id: UUID | None


def rotate_refresh(conn: Connection, old_hash: bytes, new_hash: bytes, *, token_ttl: int) -> Rotation:
    row = conn.execute(
        "SELECT * FROM local_auth_rotate_refresh(%s, %s, %s)", (old_hash, new_hash, timedelta(seconds=token_ttl))
    ).fetchone()
    return Rotation(outcome=row["outcome"], user_id=row["user_id"], family_id=row["family_id"])


def revoke_session(conn: Connection, refresh_hash: bytes, *, reason: str = "logout") -> tuple[UUID, UUID] | None:
    """Revoke the family of a refresh token; returns (user id, family id) or None if unknown."""
    row = conn.execute("SELECT * FROM local_auth_revoke_session(%s, %s)", (refresh_hash, reason)).fetchone()
    return (row["user_id"], row["family_id"]) if row else None


def revoke_user_sessions(conn: Connection, user_id: UUID, *, reason: str) -> int:
    return int(
        conn.execute("SELECT local_auth_revoke_user_sessions(%s, %s) AS n", (user_id, reason)).fetchone()["n"]
    )


def session_active(conn: Connection, session_id: UUID | str, user_id: UUID | str) -> bool:
    try:
        family, user = UUID(str(session_id)), UUID(str(user_id))
    except ValueError:
        return False
    return bool(
        conn.execute("SELECT local_auth_session_active(%s, %s) AS active", (family, user)).fetchone()["active"]
    )


def member_tenants(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    """Active tenants (`tenant_id`, `slug`) where the user has an active membership."""
    return conn.execute("SELECT * FROM local_auth_member_tenants(%s)", (user_id,)).fetchall()


# --------------------------------------------------------------------------- password reset


def create_reset_token(conn: Connection, user_id: UUID, reset_hash: bytes, *, ttl: int) -> None:
    conn.execute(
        "SELECT local_auth_create_reset_token(%s, %s, %s)", (user_id, reset_hash, timedelta(seconds=ttl))
    )


def consume_reset_token(conn: Connection, reset_hash: bytes) -> UUID | None:
    """The user id of a valid reset token (marked used), or None."""
    return conn.execute("SELECT local_auth_consume_reset_token(%s) AS user_id", (reset_hash,)).fetchone()["user_id"]


# --------------------------------------------------------------------------- users


def create_local_user(
    conn: Connection, *, issuer: str, email: str, display_name: str | None, password_hash: str
) -> UUID:
    """Create a user, its identity under the local issuer (subject = user id) and its credential.

    Run inside a transaction. Raises psycopg UniqueViolation when the email already has a
    local credential.
    """
    user_id = conn.execute(
        "INSERT INTO users (email, display_name) VALUES (%s, %s) RETURNING id",
        (normalize_email(email), display_name),
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO user_identities (issuer, subject, user_id) VALUES (%s, %s, %s)", (issuer, str(user_id), user_id)
    )
    create_credential(conn, user_id, email, password_hash)
    return user_id


def get_user(conn: Connection, user_id: UUID) -> dict[str, Any] | None:
    return conn.execute("SELECT id, email, display_name, status FROM users WHERE id = %s", (user_id,)).fetchone()


# --------------------------------------------------------------------------- invitations (tenant_tx)

_INVITATION_COLUMNS = (
    "id, email, tenant_role, can_create_projects, invited_by, created_at, expires_at, accepted_at, "
    "accepted_by, revoked_at"
)


def create_invitation(
    conn: Connection,
    *,
    email: str,
    tenant_role: TenantRole,
    can_create_projects: bool,
    token_hash: bytes,
    ttl: int,
) -> dict[str, Any]:
    """Invite `email` into the current tenant; an open invitation for the same email is revoked."""
    address = normalize_email(email)
    conn.execute(
        "UPDATE tenant_invitations SET revoked_at = now() "
        "WHERE email = %s AND accepted_at IS NULL AND revoked_at IS NULL",
        (address,),
    )
    return conn.execute(
        f"""
        INSERT INTO tenant_invitations (email, tenant_role, can_create_projects, token_hash, expires_at)
        VALUES (%s, %s, %s, %s, now() + %s)
        RETURNING {_INVITATION_COLUMNS}
        """,
        (address, tenant_role.value, can_create_projects, token_hash, timedelta(seconds=ttl)),
    ).fetchone()


def list_invitations(
    conn: Connection, *, limit: int | None = None, after: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    """The current tenant's invitations, newest first (`created_at`, `id`; no token material).

    `limit` / `after`: keyset page, rows after the `(created_at, id)` key `after`.
    """
    keyset, keyset_params = keyset_condition(("created_at", "id"), after, descending=True)
    limit_sql, limit_params = limit_clause(limit)
    return conn.execute(
        f"SELECT {_INVITATION_COLUMNS} FROM tenant_invitations WHERE {keyset} "
        f"ORDER BY created_at DESC, id DESC {limit_sql}",
        [*keyset_params, *limit_params],
    ).fetchall()


def revoke_invitation(conn: Connection, invitation_id: UUID) -> dict[str, Any] | None:
    """Revoke an open invitation; None when unknown, accepted or already revoked."""
    return conn.execute(
        f"""
        UPDATE tenant_invitations SET revoked_at = now()
        WHERE id = %s AND accepted_at IS NULL AND revoked_at IS NULL
        RETURNING {_INVITATION_COLUMNS}
        """,
        (invitation_id,),
    ).fetchone()


def open_invitation_by_hash(conn: Connection, token_hash: bytes, *, lock: bool = False) -> dict[str, Any] | None:
    """The current tenant's open, unexpired invitation with this token hash."""
    return conn.execute(
        f"""
        SELECT {_INVITATION_COLUMNS} FROM tenant_invitations
        WHERE token_hash = %s AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()
        {"FOR UPDATE" if lock else ""}
        """,
        (token_hash,),
    ).fetchone()


def mark_invitation_accepted(conn: Connection, invitation_id: UUID, user_id: UUID) -> None:
    conn.execute(
        "UPDATE tenant_invitations SET accepted_at = now(), accepted_by = %s WHERE id = %s", (user_id, invitation_id)
    )


# --------------------------------------------------------------------------- MFA (core/0009)


@dataclass(frozen=True)
class MfaState:
    secret_ciphertext: str
    confirmed_at: Any  # datetime | None
    last_used_step: int | None
    recovery_codes_remaining: int

    @property
    def enabled(self) -> bool:
        return self.confirmed_at is not None


def mfa_state(conn: Connection, user_id: UUID) -> MfaState | None:
    row = conn.execute("SELECT * FROM local_auth_mfa_state(%s)", (user_id,)).fetchone()
    return MfaState(**row) if row else None


def mfa_begin(conn: Connection, user_id: UUID, ciphertext: str) -> bool:
    """Store a pending secret (replacing a pending one); False when MFA is already active."""
    return bool(conn.execute("SELECT local_auth_mfa_begin(%s, %s) AS ok", (user_id, ciphertext)).fetchone()["ok"])


def mfa_confirm(conn: Connection, user_id: UUID, step: int, code_hashes: list[bytes]) -> bool:
    return bool(
        conn.execute(
            "SELECT local_auth_mfa_confirm(%s, %s, %s) AS ok", (user_id, step, code_hashes)
        ).fetchone()["ok"]
    )


def mfa_use_step(conn: Connection, user_id: UUID, step: int, new_ciphertext: str | None = None) -> bool:
    """Record an accepted time step; False when it is not newer than the last one (replay)."""
    return bool(
        conn.execute(
            "SELECT local_auth_mfa_use_step(%s, %s, %s) AS ok", (user_id, step, new_ciphertext)
        ).fetchone()["ok"]
    )


def mfa_use_recovery_code(conn: Connection, user_id: UUID, code_hash: bytes) -> bool:
    return bool(
        conn.execute("SELECT local_auth_mfa_use_recovery_code(%s, %s) AS ok", (user_id, code_hash)).fetchone()["ok"]
    )


def mfa_replace_recovery_codes(conn: Connection, user_id: UUID, code_hashes: list[bytes]) -> bool:
    return bool(
        conn.execute(
            "SELECT local_auth_mfa_replace_recovery_codes(%s, %s) AS ok", (user_id, code_hashes)
        ).fetchone()["ok"]
    )


def mfa_delete(conn: Connection, user_id: UUID) -> bool:
    return bool(conn.execute("SELECT local_auth_mfa_delete(%s) AS found", (user_id,)).fetchone()["found"])


def mfa_create_challenge(conn: Connection, user_id: UUID, challenge_hash: bytes, *, ttl: int) -> None:
    conn.execute(
        "SELECT local_auth_mfa_create_challenge(%s, %s, %s)", (user_id, challenge_hash, timedelta(seconds=ttl))
    )


def mfa_challenge_attempt(conn: Connection, challenge_hash: bytes, *, max_attempts: int) -> UUID | None:
    """Count an attempt; the challenge's user while it is usable, else None."""
    row = conn.execute(
        "SELECT local_auth_mfa_challenge_attempt(%s, %s) AS user_id", (challenge_hash, max_attempts)
    ).fetchone()
    return row["user_id"] if row else None


def mfa_challenge_consume(conn: Connection, challenge_hash: bytes) -> bool:
    return bool(
        conn.execute("SELECT local_auth_mfa_challenge_consume(%s) AS ok", (challenge_hash,)).fetchone()["ok"]
    )


def set_session_amr(conn: Connection, session_id: UUID, user_id: UUID, amr: list[str]) -> None:
    conn.execute("SELECT local_auth_set_session_amr(%s, %s, %s)", (session_id, user_id, amr))


def session_amr(conn: Connection, session_id: UUID) -> list[str]:
    row = conn.execute("SELECT local_auth_session_amr(%s) AS amr", (session_id,)).fetchone()
    return list(row["amr"] or ["pwd"]) if row else ["pwd"]


def member_tenant_policies(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    """Active memberships (`tenant_id`, `slug`, `mfa_required`) of a user across tenants."""
    return conn.execute("SELECT * FROM local_auth_member_tenant_policies(%s)", (user_id,)).fetchall()


# --------------------------------------------------------------------------- tenant security policy (tenant_tx)


def get_security_policy(conn: Connection) -> dict[str, Any]:
    """The current tenant's policy (defaults when never set)."""
    row = conn.execute("SELECT mfa_required, updated_by, updated_at FROM tenant_security_policies").fetchone()
    return row or {"mfa_required": False, "updated_by": None, "updated_at": None}


def set_security_policy(conn: Connection, *, mfa_required: bool) -> dict[str, Any]:
    return conn.execute(
        """
        INSERT INTO tenant_security_policies (mfa_required) VALUES (%s)
        ON CONFLICT (tenant_id) DO UPDATE
            SET mfa_required = EXCLUDED.mfa_required, updated_by = app_current_user(), updated_at = now()
        RETURNING mfa_required, updated_by, updated_at
        """,
        (mfa_required,),
    ).fetchone()
