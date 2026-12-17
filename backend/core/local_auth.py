"""Local-account flows: login, sessions (refresh rotation), password change/reset, invitations.

The HTTP layer (`backend/api/routes/auth.py`) adds rate limits, CSRF checks, cookies and
responses; everything here takes an autocommit connection of the runtime role.

Security properties:

- Generic failures: every login failure (unknown email, wrong password, locked or disabled
  account) raises the same `InvalidCredentialsError`; the `reason` is for audit/logs only.
- Constant-time behaviour: unknown emails and locked accounts still run one argon2
  verification (`dummy_verify`).
- Lockout: LOCAL_AUTH_LOCKOUT_THRESHOLD consecutive failures lock for LOCAL_AUTH_LOCKOUT_SECONDS.
- Sessions are refresh token families; tokens rotate on every refresh and presenting a rotated
  token again revokes the whole family (`RefreshReuseError`). Password change/reset revoke every
  session of the user. Local access tokens carry the session id and are refused once it ends.
- Audit: events go to `audit_events` of each tenant where the user is an active member (the log
  is tenant-owned); attempts on unknown emails have no tenant and are only logged, without the
  email. Details never contain passwords, tokens or hashes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import psycopg

from backend.core.auth_housekeeping import record_session_client
from backend.core.config import settings
from backend.core.local_tokens import issue_access_token, new_opaque_token, token_hash
from backend.core.notifier import Notification, link_for
from backend.core.passwords import (
    check_password_policy,
    dummy_verify,
    hash_password,
    needs_rehash,
    verify_password,
)
from backend.core.rbac import TenantRole
from backend.db import local_accounts as db
from backend.db.audit import record_event
from backend.db.database import Connection
from backend.db.memberships import upsert_tenant_membership
from backend.db.tenancy import TenantContext, get_tenant_by_slug, tenant_tx

logger = logging.getLogger(__name__)


class InvalidCredentialsError(Exception):
    """Login failed. `str()` is the generic message returned to clients."""

    def __init__(self, reason: str, user_id: UUID | None = None) -> None:
        super().__init__("Invalid email or password.")
        self.reason = reason  # unknown | locked | password | disabled (audit/logs only)
        self.user_id = user_id


class RefreshError(Exception):
    """The refresh token is unknown, expired or revoked (generic 401)."""

    def __init__(self, outcome: str, user_id: UUID | None = None, family_id: UUID | None = None) -> None:
        super().__init__("Invalid or expired refresh token.")
        self.outcome = outcome
        self.user_id = user_id
        self.family_id = family_id


class RefreshReuseError(RefreshError):
    """A rotated refresh token was presented again: its session is now revoked."""


class InvalidTokenError(Exception):
    """An invitation or reset token is unknown, used, revoked or expired (generic 400)."""


class LocalAccountError(Exception):
    """A rule violation whose message is safe to return (e.g. wrong current password)."""


@dataclass(frozen=True)
class Session:
    """A signed-in local session: access token, the new refresh token and who it is for."""

    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_in: int
    session_id: UUID
    user_id: UUID
    email: str
    display_name: str | None
    tenants: list[dict[str, Any]] = field(default_factory=list)  # {"id", "slug"}


# --------------------------------------------------------------------------- audit


def audit_for_user(
    conn: Connection,
    user_id: UUID,
    action: str,
    *,
    outcome: str = "allowed",
    details: dict[str, Any] | None = None,
    tenants: list[dict[str, Any]] | None = None,
) -> None:
    """Record one event in every tenant where the user is an active member (own transactions)."""
    try:
        rows = tenants if tenants is not None else db.member_tenants(conn, user_id)
        for row in rows:
            tenant_id = row.get("tenant_id") or row.get("id")
            with tenant_tx(conn, TenantContext(tenant_id=tenant_id, slug=str(row["slug"]), user_id=user_id)):
                record_event(conn, action, f"user:{user_id}", outcome=outcome, details=details or {})
    except Exception:  # noqa: BLE001 - auditing must not turn an auth answer into a 500
        logger.exception("Could not audit %s for a local account.", action)


# --------------------------------------------------------------------------- login and sessions


def authenticate(conn: Connection, email: str, password: str) -> db.Credential:
    """Check an email/password pair; raises InvalidCredentialsError (generic) on any failure."""
    credential = db.credential_by_email(conn, email)
    if credential is None:
        dummy_verify(password)
        raise InvalidCredentialsError("unknown")
    locked_until = credential.locked_until
    if locked_until is not None and locked_until > datetime.now(timezone.utc):
        dummy_verify(password)
        raise InvalidCredentialsError("locked", credential.user_id)
    if not verify_password(credential.password_hash, password):
        locked = db.register_failure(
            conn,
            credential.user_id,
            max_attempts=settings.LOCAL_AUTH_LOCKOUT_THRESHOLD,
            lockout_seconds=settings.LOCAL_AUTH_LOCKOUT_SECONDS,
        )
        raise InvalidCredentialsError("locked_now" if locked else "password", credential.user_id)
    if not credential.active:
        raise InvalidCredentialsError("disabled", credential.user_id)
    db.register_success(conn, credential.user_id, hash_password(password) if needs_rehash(credential.password_hash) else None)
    return credential


def _tenants(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    return [{"id": row["tenant_id"], "slug": row["slug"]} for row in db.member_tenants(conn, user_id)]


def _access_session(
    conn: Connection, *, user_id: UUID, session_id: UUID, refresh_token: str, email: str, display_name: str | None
) -> Session:
    tenants = _tenants(conn, user_id)
    access = issue_access_token(
        user_id=user_id,
        session_id=session_id,
        tenant_ids=[str(t["id"]) for t in tenants],
        email=email,
        name=display_name,
    )
    return Session(
        access_token=access.token,
        expires_in=access.expires_in,
        refresh_token=refresh_token,
        refresh_expires_in=settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS,
        session_id=session_id,
        user_id=user_id,
        email=email,
        display_name=display_name,
        tenants=tenants,
    )


def open_session(conn: Connection, user_id: UUID, email: str, display_name: str | None) -> Session:
    """A new session (refresh token family) and its first access token."""
    refresh = new_opaque_token()
    session_id = db.open_session(
        conn,
        user_id,
        token_hash(refresh),
        token_ttl=settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS,
        session_ttl=settings.LOCAL_AUTH_SESSION_MAX_SECONDS,
    )
    record_session_client(conn, session_id)
    return _access_session(
        conn, user_id=user_id, session_id=session_id, refresh_token=refresh, email=email, display_name=display_name
    )


def login(conn: Connection, email: str, password: str) -> Session:
    credential = authenticate(conn, email, password)
    return open_session(conn, credential.user_id, credential.email, credential.display_name)


def refresh(conn: Connection, refresh_token: str) -> Session:
    """Rotate a refresh token; raises RefreshReuseError (family revoked) or RefreshError."""
    new_token = new_opaque_token()
    rotation = db.rotate_refresh(
        conn, token_hash(refresh_token), token_hash(new_token), token_ttl=settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS
    )
    if rotation.outcome == "reused":
        raise RefreshReuseError(rotation.outcome, rotation.user_id, rotation.family_id)
    if rotation.outcome != "rotated" or rotation.user_id is None or rotation.family_id is None:
        raise RefreshError(rotation.outcome, rotation.user_id, rotation.family_id)
    credential = db.credential_by_user(conn, rotation.user_id)
    if credential is None:  # pragma: no cover - the rotation already checked the credential
        raise RefreshError("revoked", rotation.user_id, rotation.family_id)
    record_session_client(conn, rotation.family_id)
    return _access_session(
        conn,
        user_id=rotation.user_id,
        session_id=rotation.family_id,
        refresh_token=new_token,
        email=credential.email,
        display_name=credential.display_name,
    )


def logout(conn: Connection, refresh_token: str) -> tuple[UUID, UUID] | None:
    """Revoke the session of a refresh token; (user id, session id) or None when unknown."""
    return db.revoke_session(conn, token_hash(refresh_token), reason="logout")


# --------------------------------------------------------------------------- passwords


def change_password(conn: Connection, user_id: UUID, current_password: str, new_password: str) -> Session:
    """Check the current password, store the new one, end every session, open a fresh one."""
    credential = db.credential_by_user(conn, user_id)
    if credential is None or not credential.active:
        raise LocalAccountError("This account has no local password.")
    locked_until = credential.locked_until
    if locked_until is not None and locked_until > datetime.now(timezone.utc):
        dummy_verify(current_password)
        raise LocalAccountError("The current password is incorrect.")
    if not verify_password(credential.password_hash, current_password):
        db.register_failure(
            conn,
            user_id,
            max_attempts=settings.LOCAL_AUTH_LOCKOUT_THRESHOLD,
            lockout_seconds=settings.LOCAL_AUTH_LOCKOUT_SECONDS,
        )
        raise LocalAccountError("The current password is incorrect.")
    check_password_policy(new_password, email=credential.email)
    if verify_password(credential.password_hash, new_password):
        raise LocalAccountError("The new password must differ from the current one.")
    db.set_password(conn, user_id, hash_password(new_password), reason="password_changed")
    return open_session(conn, user_id, credential.email, credential.display_name)


def request_password_reset(conn: Connection, email: str) -> tuple[Notification, UUID] | None:
    """Create a reset token for an active local account; None for unknown/disabled emails.

    The caller answers the same way in both cases and sends the notification in the background.
    """
    credential = db.credential_by_email(conn, email)
    if credential is None or not credential.active:
        return None
    token = new_opaque_token()
    db.create_reset_token(conn, credential.user_id, token_hash(token), ttl=settings.LOCAL_AUTH_RESET_TOKEN_TTL_SECONDS)
    expires = datetime.now(timezone.utc).timestamp() + settings.LOCAL_AUTH_RESET_TOKEN_TTL_SECONDS
    notification = Notification(
        kind="password_reset",
        email=credential.email,
        link=link_for("password_reset", token),
        expires_at=datetime.fromtimestamp(expires, timezone.utc),
    )
    return notification, credential.user_id


def reset_password(conn: Connection, token: str, new_password: str) -> UUID:
    """Consume a reset token and set the password; ends every session. Returns the user id."""
    check_password_policy(new_password)
    user_id = db.consume_reset_token(conn, token_hash(token))
    if user_id is None:
        raise InvalidTokenError("Invalid or expired token.")
    db.set_password(conn, user_id, hash_password(new_password), reason="password_reset")
    return user_id


# --------------------------------------------------------------------------- invitations


def invitation_token(tenant_id: UUID) -> str:
    """`<tenant uuid>.<secret>`: the tenant part routes the lookup to the right RLS scope."""
    return f"{tenant_id}.{new_opaque_token()}"


def _parse_invitation_token(token: str) -> UUID:
    tenant_part, dot, secret = (token or "").partition(".")
    if not dot or len(secret) < 32:
        raise InvalidTokenError("Invalid or expired invitation.")
    try:
        return UUID(tenant_part)
    except ValueError as exc:
        raise InvalidTokenError("Invalid or expired invitation.") from exc


def invite(
    conn: Connection,
    tenant: TenantContext,
    *,
    email: str,
    tenant_role: TenantRole,
    can_create_projects: bool = False,
    tenant_name: str | None = None,
) -> tuple[dict[str, Any], Notification]:
    """Create an invitation in `tenant` (revoking an open one for the same email) and audit it.

    Returns the invitation row and the notification carrying the one-time link. The token is
    never stored or returned otherwise.
    """
    token = invitation_token(tenant.tenant_id)
    with tenant_tx(conn, tenant):
        row = db.create_invitation(
            conn,
            email=email,
            tenant_role=tenant_role,
            can_create_projects=can_create_projects,
            token_hash=token_hash(token),
            ttl=settings.LOCAL_AUTH_INVITATION_TTL_SECONDS,
        )
        record_event(
            conn,
            "tenant.manage_users",
            f"invitation:{row['id']}",
            details={
                "change": "invite",
                "email": row["email"],
                "tenant_role": row["tenant_role"],
                "can_create_projects": row["can_create_projects"],
            },
        )
    notification = Notification(
        kind="invitation",
        email=row["email"],
        link=link_for("invitation", token),
        expires_at=row["expires_at"],
        tenant=tenant_name or tenant.slug,
    )
    return row, notification


def accept_invitation(conn: Connection, token: str, password: str, display_name: str | None = None) -> Session:
    """Join the invitation's tenant: create the local account (setting `password`) or, if the
    email already has one, prove it with its password. Single use. Returns a new session."""
    tenant_id = _parse_invitation_token(token)
    hashed = token_hash(token)
    tenant_row = conn.execute("SELECT id, slug, status FROM tenants WHERE id = %s", (tenant_id,)).fetchone()
    if tenant_row is None or tenant_row["status"] != "active":
        raise InvalidTokenError("Invalid or expired invitation.")
    tenant = TenantContext(tenant_id=tenant_id, slug=str(tenant_row["slug"]))
    with tenant_tx(conn, tenant, read_only=True):
        invitation = db.open_invitation_by_hash(conn, hashed)
    if invitation is None:
        raise InvalidTokenError("Invalid or expired invitation.")

    # Slow work (argon2) before the write transaction.
    existing = db.credential_by_email(conn, invitation["email"])
    new_hash: str | None = None
    if existing is not None:
        try:
            authenticate(conn, invitation["email"], password)
        except InvalidCredentialsError as exc:
            raise InvalidTokenError("Invalid invitation or password.") from exc
    else:
        check_password_policy(password, email=invitation["email"])
        new_hash = hash_password(password)
    name = (display_name or "").strip() or None

    try:
        with tenant_tx(conn, tenant):
            locked = db.open_invitation_by_hash(conn, hashed, lock=True)
            if locked is None or locked["id"] != invitation["id"]:
                raise InvalidTokenError("Invalid or expired invitation.")
            if existing is not None:
                user_id = existing.user_id
            else:
                user_id = db.create_local_user(
                    conn,
                    issuer=settings.LOCAL_AUTH_ISSUER,
                    email=invitation["email"],
                    display_name=name,
                    password_hash=str(new_hash),
                )
            conn.execute("SELECT set_config('app.user_id', %s, true)", (str(user_id),))
            upsert_tenant_membership(
                conn,
                user_id,
                TenantRole(invitation["tenant_role"]),
                can_create_projects=bool(invitation["can_create_projects"]),
            )
            db.mark_invitation_accepted(conn, invitation["id"], user_id)
            record_event(
                conn,
                "tenant.invitation_accept",
                f"invitation:{invitation['id']}",
                details={"tenant_role": invitation["tenant_role"], "new_account": existing is None},
            )
    except psycopg.errors.UniqueViolation as exc:  # the same email registered concurrently
        raise InvalidTokenError("Invalid or expired invitation.") from exc

    email = existing.email if existing else invitation["email"]
    display = existing.display_name if existing else name
    return open_session(conn, user_id, email, display)


def tenant_display_name(conn: Connection, slug: str) -> str | None:
    row = get_tenant_by_slug(conn, slug)
    return str(row["name"]) if row else None
