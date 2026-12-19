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
- MFA (TOTP, `backend.core.mfa`): when the account has an active factor, a correct password
  only yields an `MfaChallenge` (short-lived, single-use, attempt-limited token); the session
  opens after `verify_mfa_login`. The lockout counter is not reset by the password step of an
  MFA account, so wrong codes and wrong passwords share LOCAL_AUTH_LOCKOUT_THRESHOLD. Sessions
  remember their methods (`amr`: `pwd`, plus `otp`/`mfa` after a second factor).
- Audit: events go to `audit_events` of each tenant where the user is an active member (the log
  is tenant-owned); attempts on unknown emails have no tenant and are only logged, without the
  email. Details never contain passwords, tokens or hashes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import psycopg

from backend.core import mfa, passkeys
from backend.core.auth_housekeeping import record_session_client, sign_in_notice_due
from backend.core.config import settings
from backend.core.local_tokens import issue_access_token, new_opaque_token, token_hash
from backend.core.notifier import Notification, link_for
from backend.core.request_context import current_client
from backend.core.passwords import (
    check_password_policy,
    dummy_verify,
    hash_password,
    needs_rehash,
    verify_password,
)
from backend.core.rbac import TenantRole
from backend.db import local_accounts as db
from backend.db import webauthn_credentials
from backend.db.audit import record_event
from backend.db.database import Connection
from backend.db.memberships import upsert_tenant_membership
from backend.db.tenancy import TenantContext, find_tenants_by_ids, get_tenant_by_slug, tenant_tx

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


class MfaStateError(LocalAccountError):
    """The MFA operation does not fit the factor's state (already enabled, not enrolled)."""


class SecondFactorError(Exception):
    """A TOTP or recovery code was refused. `str()` is generic; `reason` is for audit only."""

    def __init__(self, reason: str, user_id: UUID | None = None) -> None:
        super().__init__("Invalid verification code.")
        self.reason = reason  # invalid | replayed | not_enrolled | undecryptable | challenge | locked
        self.user_id = user_id


AMR_PASSWORD = ["pwd"]
AMR_TOTP = ["pwd", "otp", "mfa"]
AMR_RECOVERY_CODE = ["pwd", "mfa"]
MFA_METHODS = ["totp", "recovery_code"]
PASSKEY_METHOD = "webauthn"


def passkeys_enabled() -> bool:
    return settings.LOCAL_AUTH_WEBAUTHN_ENABLED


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
    amr: list[str] = field(default_factory=lambda: list(AMR_PASSWORD))
    # A tenant of the user requires MFA and this session has no second factor (enrol first).
    mfa_enrollment_required: bool = False
    # "New sign-in" security email to send in the background (LOCAL_AUTH_SIGNIN_NOTICE).
    sign_in_notice: Notification | None = None


@dataclass(frozen=True)
class MfaChallenge:
    """Password accepted, second factor pending: no access token yet."""

    mfa_token: str
    expires_in: int
    user_id: UUID
    methods: list[str] = field(default_factory=lambda: list(MFA_METHODS))
    # PublicKeyCredentialRequestOptions when "webauthn" is among the methods.
    webauthn_options: dict[str, Any] | None = None


def has_second_factor(amr: list[str] | tuple[str, ...] | None) -> bool:
    return "mfa" in (amr or ())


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
    if not mfa_enabled(conn, credential.user_id):
        db.register_success(
            conn, credential.user_id, hash_password(password) if needs_rehash(credential.password_hash) else None
        )
    # MFA accounts: the failure counter is only cleared after the second factor (and an
    # outdated hash is upgraded at the next password change), so alternating a correct password
    # with wrong codes cannot escape the lockout.
    return credential


def mfa_enabled(conn: Connection, user_id: UUID) -> bool:
    state = db.mfa_state(conn, user_id)
    return state is not None and state.enabled


def _tenant_policies(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    return [
        {"id": row["tenant_id"], "slug": row["slug"], "mfa_required": bool(row["mfa_required"])}
        for row in db.member_tenant_policies(conn, user_id)
    ]


def _access_session(
    conn: Connection,
    *,
    user_id: UUID,
    session_id: UUID,
    refresh_token: str,
    email: str,
    display_name: str | None,
    amr: list[str],
) -> Session:
    policies = _tenant_policies(conn, user_id)
    tenants = [{"id": t["id"], "slug": t["slug"]} for t in policies]
    access = issue_access_token(
        user_id=user_id,
        session_id=session_id,
        tenant_ids=[str(t["id"]) for t in tenants],
        email=email,
        name=display_name,
        amr=amr,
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
        amr=list(amr),
        mfa_enrollment_required=not has_second_factor(amr) and any(t["mfa_required"] for t in policies),
    )


def _sign_in_notice(email: str) -> Notification:
    client = current_client()
    when = datetime.now(timezone.utc)
    details = [f"on {when:%Y-%m-%d %H:%M} UTC"]
    if client.user_agent:
        details.append(f"with {client.user_agent}")
    if client.ip_prefix:
        details.append(f"from network {client.ip_prefix}")
    return Notification(
        kind="security_notice",
        email=email,
        message=f"A new sign-in to your account was made {', '.join(details)}.",
    )


def open_session(
    conn: Connection,
    user_id: UUID,
    email: str,
    display_name: str | None,
    amr: list[str] | None = None,
    *,
    sign_in: bool = False,
) -> Session:
    """A new session (refresh token family) and its first access token.

    `sign_in`: the session follows a password (+ second factor) sign-in; the returned session
    may carry a "new sign-in" notice for the caller to send in the background.
    """
    methods = list(amr or AMR_PASSWORD)
    refresh = new_opaque_token()
    session_id = db.open_session(
        conn,
        user_id,
        token_hash(refresh),
        token_ttl=settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS,
        session_ttl=settings.LOCAL_AUTH_SESSION_MAX_SECONDS,
    )
    notice = _sign_in_notice(email) if sign_in and sign_in_notice_due(conn, user_id, session_id) else None
    record_session_client(conn, session_id)
    if methods != AMR_PASSWORD:
        db.set_session_amr(conn, session_id, user_id, methods)
    session = _access_session(
        conn,
        user_id=user_id,
        session_id=session_id,
        refresh_token=refresh,
        email=email,
        display_name=display_name,
        amr=methods,
    )
    return replace(session, sign_in_notice=notice) if notice else session


def _challenge(conn: Connection, user_id: UUID) -> MfaChallenge:
    token = new_opaque_token()
    ttl = settings.LOCAL_AUTH_MFA_CHALLENGE_TTL_SECONDS
    db.mfa_create_challenge(conn, user_id, token_hash(token), ttl=ttl)
    credentials = webauthn_credentials.list_for_user(conn, user_id) if passkeys_enabled() else []
    if not credentials:
        return MfaChallenge(mfa_token=token, expires_in=ttl, user_id=user_id)
    return MfaChallenge(
        mfa_token=token,
        expires_in=ttl,
        user_id=user_id,
        methods=[*MFA_METHODS, PASSKEY_METHOD],
        webauthn_options=passkeys.authentication_options(token, credentials),
    )


def login(conn: Connection, email: str, password: str) -> Session | MfaChallenge:
    """Password step. Accounts with an active factor get an `MfaChallenge`, not a session."""
    credential = authenticate(conn, email, password)
    if mfa_enabled(conn, credential.user_id):
        return _challenge(conn, credential.user_id)
    return open_session(conn, credential.user_id, credential.email, credential.display_name, sign_in=True)


def verify_mfa_login(
    conn: Connection, mfa_token: str, code: str, *, before_check: Callable[[UUID], None] | None = None
) -> Session:
    """Second step: a TOTP or recovery code for a challenge → the session.

    Raises SecondFactorError (generic message) when the challenge is unknown, expired, spent
    (LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS) or the code is wrong or replayed. Wrong codes count
    towards the account lockout.
    """
    def check(user_id: UUID) -> list[str]:
        method = verify_second_factor(conn, user_id, code)
        return AMR_TOTP if method == "totp" else AMR_RECOVERY_CODE

    return _complete_mfa_login(conn, mfa_token, check, before_check)


def verify_passkey_login(
    conn: Connection,
    mfa_token: str,
    credential: dict[str, Any],
    *,
    before_check: Callable[[UUID], None] | None = None,
) -> Session:
    """Second step with a passkey: a WebAuthn assertion over the challenge's options → the session.

    Same challenge, attempt and lockout rules as `verify_mfa_login`; `amr` gets `hwk` (device-bound
    passkey) or `swk` (synced passkey).
    """

    def check(user_id: UUID) -> list[str]:
        if not passkeys_enabled():
            raise SecondFactorError("not_enrolled", user_id)
        try:
            credential_id = passkeys.credential_id_of(credential)
        except passkeys.PasskeyError as exc:
            raise SecondFactorError("invalid", user_id) from exc
        row = webauthn_credentials.get(conn, user_id, credential_id)
        if row is None:
            raise SecondFactorError("invalid", user_id)
        try:
            sign_count, backed_up = passkeys.verify_assertion(
                mfa_token, credential, public_key=bytes(row["public_key"]), sign_count=int(row["sign_count"])
            )
        except passkeys.PasskeyError as exc:
            raise SecondFactorError("invalid", user_id) from exc
        if not webauthn_credentials.record_use(conn, row["id"], sign_count=sign_count, backed_up=backed_up):
            raise SecondFactorError("replayed", user_id)  # counter went backwards: cloned key?
        return passkeys.amr_for(backed_up)

    return _complete_mfa_login(conn, mfa_token, check, before_check)


def _complete_mfa_login(
    conn: Connection,
    mfa_token: str,
    check: Callable[[UUID], list[str]],
    before_check: Callable[[UUID], None] | None,
) -> Session:
    """Count an attempt on the challenge, check the account, run `check` (→ amr), open the session."""
    challenge = token_hash(mfa_token or "")
    user_id = db.mfa_challenge_attempt(conn, challenge, max_attempts=settings.LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS)
    if user_id is None:
        raise SecondFactorError("challenge")
    if before_check is not None:
        before_check(user_id)  # e.g. a per-account rate limit (may raise)
    credential = db.credential_by_user(conn, user_id)
    locked_until = credential.locked_until if credential else None
    if credential is None or not credential.active or (locked_until is not None and locked_until > datetime.now(timezone.utc)):
        db.mfa_challenge_consume(conn, challenge)
        raise SecondFactorError("locked", user_id)
    try:
        amr = check(user_id)
    except SecondFactorError:
        db.register_failure(
            conn,
            user_id,
            max_attempts=settings.LOCAL_AUTH_LOCKOUT_THRESHOLD,
            lockout_seconds=settings.LOCAL_AUTH_LOCKOUT_SECONDS,
        )
        raise
    if not db.mfa_challenge_consume(conn, challenge):  # a concurrent request won the challenge
        raise SecondFactorError("challenge", user_id)
    db.register_success(conn, user_id, None)
    return open_session(conn, user_id, credential.email, credential.display_name, amr, sign_in=True)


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
        amr=db.session_amr(conn, rotation.family_id),
    )


def logout(conn: Connection, refresh_token: str) -> tuple[UUID, UUID] | None:
    """Revoke the session of a refresh token; (user id, session id) or None when unknown."""
    return db.revoke_session(conn, token_hash(refresh_token), reason="logout")


# --------------------------------------------------------------------------- passwords


def _verify_current_password(conn: Connection, user_id: UUID, password: str) -> db.Credential:
    """Re-authentication of a signed-in user (password change, MFA changes). Counts failures."""
    credential = db.credential_by_user(conn, user_id)
    if credential is None or not credential.active:
        raise LocalAccountError("This account has no local password.")
    locked_until = credential.locked_until
    if locked_until is not None and locked_until > datetime.now(timezone.utc):
        dummy_verify(password)
        raise LocalAccountError("The current password is incorrect.")
    if not verify_password(credential.password_hash, password):
        db.register_failure(
            conn,
            user_id,
            max_attempts=settings.LOCAL_AUTH_LOCKOUT_THRESHOLD,
            lockout_seconds=settings.LOCAL_AUTH_LOCKOUT_SECONDS,
        )
        raise LocalAccountError("The current password is incorrect.")
    return credential


def change_password(
    conn: Connection, user_id: UUID, current_password: str, new_password: str, amr: list[str] | None = None
) -> Session:
    """Check the current password, store the new one, end every session, open a fresh one.

    The new session keeps the methods of the caller's session (`amr`): a session that passed the
    second factor stays MFA-verified.
    """
    credential = _verify_current_password(conn, user_id, current_password)
    check_password_policy(new_password, email=credential.email)
    if verify_password(credential.password_hash, new_password):
        raise LocalAccountError("The new password must differ from the current one.")
    db.set_password(conn, user_id, hash_password(new_password), reason="password_changed")
    methods = list(amr) if amr and has_second_factor(amr) and mfa_enabled(conn, user_id) else AMR_PASSWORD
    return open_session(conn, user_id, credential.email, credential.display_name, methods)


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


def accept_invitation(
    conn: Connection, token: str, password: str, display_name: str | None = None
) -> Session | MfaChallenge:
    """Join the invitation's tenant: create the local account (setting `password`) or, if the
    email already has one, prove it with its password. Single use. Returns a new session, or an
    MFA challenge when the existing account has a second factor (the membership is created)."""
    tenant_id = _parse_invitation_token(token)
    hashed = token_hash(token)
    tenant_rows = find_tenants_by_ids(conn, [str(tenant_id)])
    tenant_row = tenant_rows[0] if tenant_rows else None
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

    if existing is not None and mfa_enabled(conn, user_id):
        return _challenge(conn, user_id)
    email = existing.email if existing else invitation["email"]
    display = existing.display_name if existing else name
    return open_session(conn, user_id, email, display)


def tenant_display_name(conn: Connection, slug: str) -> str | None:
    row = get_tenant_by_slug(conn, slug)
    return str(row["name"]) if row else None


# --------------------------------------------------------------------------- MFA


def verify_second_factor(conn: Connection, user_id: UUID, code: str, *, allow_recovery_code: bool = True) -> str:
    """Check a TOTP code (each time step accepted once) or a recovery code (single use).

    Returns `totp` or `recovery_code`; raises SecondFactorError otherwise.
    """
    state = db.mfa_state(conn, user_id)
    if state is None or not state.enabled:
        raise SecondFactorError("not_enrolled", user_id)
    if allow_recovery_code and mfa.looks_like_recovery_code(code):
        if db.mfa_use_recovery_code(conn, user_id, mfa.recovery_code_hash(code)):
            return "recovery_code"
        raise SecondFactorError("invalid", user_id)
    try:
        secret, stale_key = mfa.decrypt_secret(state.secret_ciphertext, user_id)
    except mfa.SecretDecryptionError as exc:
        logger.error("The TOTP secret of a local account cannot be decrypted (%s).", exc)
        raise SecondFactorError("undecryptable", user_id) from exc
    step = mfa.match_totp(secret, code)
    if step is None:
        raise SecondFactorError("invalid", user_id)
    reencrypted = mfa.encrypt_secret(secret, user_id) if stale_key else None
    if not db.mfa_use_step(conn, user_id, step, reencrypted):
        raise SecondFactorError("replayed", user_id)
    return "totp"


@dataclass(frozen=True)
class MfaEnrollment:
    secret: str
    otpauth_uri: str


def mfa_status(conn: Connection, user_id: UUID, amr: list[str] | None = None) -> dict[str, Any]:
    state = db.mfa_state(conn, user_id)
    policies = _tenant_policies(conn, user_id)
    return {
        "enabled": bool(state and state.enabled),
        "pending": bool(state and not state.enabled),
        "recovery_codes_remaining": state.recovery_codes_remaining if state and state.enabled else 0,
        "session_verified": has_second_factor(amr),
        "required_by_tenants": [t["slug"] for t in policies if t["mfa_required"]],
        "passkeys": len(webauthn_credentials.list_for_user(conn, user_id)) if state and state.enabled else 0,
    }


def begin_mfa_enrollment(conn: Connection, user_id: UUID, password: str) -> MfaEnrollment:
    """Re-authenticate, then store a new pending secret (encrypted) and return it once."""
    credential = _verify_current_password(conn, user_id, password)
    if mfa_enabled(conn, user_id):
        raise MfaStateError("Two-factor authentication is already enabled.")
    secret = mfa.new_totp_secret()
    if not db.mfa_begin(conn, user_id, mfa.encrypt_secret(secret, user_id)):
        raise MfaStateError("Two-factor authentication is already enabled.")
    return MfaEnrollment(secret=secret, otpauth_uri=mfa.provisioning_uri(secret, credential.email))


def _recovery_codes() -> tuple[list[str], list[bytes]]:
    codes = mfa.new_recovery_codes()
    return codes, [mfa.recovery_code_hash(code) for code in codes]


def confirm_mfa_enrollment(conn: Connection, user_id: UUID, code: str) -> tuple[Session, list[str]]:
    """Activate the pending factor with a valid code: recovery codes are created (returned once),
    every other session ends and a new MFA-verified session opens."""
    state = db.mfa_state(conn, user_id)
    if state is None or state.enabled:
        raise MfaStateError("No two-factor enrolment is pending.")
    try:
        secret, _ = mfa.decrypt_secret(state.secret_ciphertext, user_id)
    except mfa.SecretDecryptionError as exc:
        raise MfaStateError("The enrolment expired: start again.") from exc
    step = mfa.match_totp(secret, code)
    if step is None:
        raise SecondFactorError("invalid", user_id)
    codes, hashes = _recovery_codes()
    if not db.mfa_confirm(conn, user_id, step, hashes):
        raise MfaStateError("No two-factor enrolment is pending.")
    credential = db.credential_by_user(conn, user_id)
    if credential is None:  # pragma: no cover - mfa_begin requires a credential
        raise LocalAccountError("This account has no local password.")
    db.revoke_user_sessions(conn, user_id, reason="mfa_changed")
    return open_session(conn, user_id, credential.email, credential.display_name, AMR_TOTP), codes


def disable_mfa(conn: Connection, user_id: UUID, password: str, code: str) -> Session:
    """Remove the factor (password + TOTP or recovery code). Ends every session, opens a new one."""
    credential = _verify_current_password(conn, user_id, password)
    if not mfa_enabled(conn, user_id):
        # A pending enrolment can be dropped with the password alone.
        if db.mfa_delete(conn, user_id):
            return open_session(conn, user_id, credential.email, credential.display_name)
        raise MfaStateError("Two-factor authentication is not enabled.")
    try:
        verify_second_factor(conn, user_id, code)
    except SecondFactorError:
        db.register_failure(
            conn,
            user_id,
            max_attempts=settings.LOCAL_AUTH_LOCKOUT_THRESHOLD,
            lockout_seconds=settings.LOCAL_AUTH_LOCKOUT_SECONDS,
        )
        raise
    db.mfa_delete(conn, user_id)
    webauthn_credentials.delete_all(conn, user_id)  # passkeys need the base factor
    db.revoke_user_sessions(conn, user_id, reason="mfa_changed")
    return open_session(conn, user_id, credential.email, credential.display_name)


def regenerate_recovery_codes(conn: Connection, user_id: UUID, code: str) -> list[str]:
    """A new set of recovery codes (the old ones stop working); needs a current TOTP code."""
    if not mfa_enabled(conn, user_id):
        raise MfaStateError("Two-factor authentication is not enabled.")
    verify_second_factor(conn, user_id, code, allow_recovery_code=False)
    codes, hashes = _recovery_codes()
    if not db.mfa_replace_recovery_codes(conn, user_id, hashes):  # pragma: no cover - checked above
        raise MfaStateError("Two-factor authentication is not enabled.")
    return codes


def reset_mfa(conn: Connection, user_id: UUID) -> bool:
    """Administrative reset: remove the factor, its passkeys and end every session. True when
    one existed."""
    found = db.mfa_delete(conn, user_id)
    removed_passkeys = webauthn_credentials.delete_all(conn, user_id)
    db.revoke_user_sessions(conn, user_id, reason="admin")
    return found or removed_passkeys > 0


# --------------------------------------------------------------------------- passkeys (WebAuthn)

PASSKEY_NAME_MAX_LENGTH = 100


def _require_passkeys(conn: Connection, user_id: UUID) -> None:
    if not passkeys_enabled():
        raise MfaStateError("Passkeys are disabled.")
    if not mfa_enabled(conn, user_id):
        raise MfaStateError("Set up an authenticator app first: passkeys are an additional second factor.")


def begin_passkey_registration(conn: Connection, user_id: UUID, password: str) -> tuple[dict[str, Any], str]:
    """Re-authenticate, then the creation options and the registration token (stateless)."""
    credential = _verify_current_password(conn, user_id, password)
    _require_passkeys(conn, user_id)
    existing = webauthn_credentials.list_for_user(conn, user_id)
    return passkeys.registration_options(user_id, credential.email, credential.display_name, existing)


def finish_passkey_registration(
    conn: Connection, user_id: UUID, registration_token: str, credential: dict[str, Any], name: str
) -> dict[str, Any]:
    """Verify the attestation and store the credential; returns its listing row."""
    _require_passkeys(conn, user_id)
    label = " ".join(name.split())[:PASSKEY_NAME_MAX_LENGTH] or "Passkey"
    try:
        verified = passkeys.verify_registration(user_id, registration_token, credential)
    except passkeys.PasskeyError as exc:
        raise LocalAccountError(str(exc)) from exc
    row_id = webauthn_credentials.add(
        conn,
        user_id,
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        transports=passkeys.transports_of(credential),
        name=label,
        backed_up=verified.credential_backed_up,
    )
    if row_id is None:
        raise MfaStateError("This passkey is already registered.")
    return next(row for row in webauthn_credentials.list_for_user(conn, user_id) if row["id"] == row_id)


def list_passkeys(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    return webauthn_credentials.list_for_user(conn, user_id)


def delete_passkey(conn: Connection, user_id: UUID, passkey_id: UUID, password: str) -> bool:
    """Remove one passkey (current password required). False when unknown or someone else's."""
    _verify_current_password(conn, user_id, password)
    return webauthn_credentials.delete(conn, user_id, passkey_id)
