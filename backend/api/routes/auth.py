"""Local accounts: login (with MFA), refresh, logout, password change/reset, invitations, MFA.

All routes live under `/api/v1/auth` and are off (404) unless LOCAL_AUTH_ENABLED (except
`GET /config`). They run before a tenant is known; see docs/authentication.md#local-accounts for
the API contract.

Protections:
- CSRF: every POST requires an `X-Requested-With` header (a custom header forces a CORS
  preflight cross-origin) and is refused when `Origin` is not an allowed origin or
  `Sec-Fetch-Site` is `cross-site`. The refresh cookie is also `SameSite=Strict` and scoped to
  this path.
- Rate limits per client IP (all routes) and per IP + email (login, reset requests); per user
  for password changes.
- Generic errors: login failures are always `401 Invalid email or password.`; reset requests
  always answer `202`.
- MFA: a login of an account with a TOTP factor answers an `MfaChallengeResponse`; the session
  opens at `POST /login/mfa`. Codes are limited per challenge (attempts), per user (rate limit)
  and count towards the account lockout; each TOTP time step is accepted once (replay).
- Audit: `auth.*` events in the user's tenants (`backend.core.local_auth.audit_for_user`).
"""

from __future__ import annotations

import logging
import math
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status

from backend.api.authorization import require_anonymous, require_local_identity
from backend.api.dependencies import RequestConnection
from backend.api.schemas.access import TenantSummary
from backend.api.schemas.auth import (
    AuthConfig,
    InvitationAccept,
    LocalUser,
    LoginRequest,
    MfaChallengeResponse,
    MfaCodeRequest,
    MfaConfirmRequest,
    MfaConfirmResponse,
    MfaDisableRequest,
    MfaEnrollRequest,
    MfaEnrollResponse,
    MfaStatus,
    MfaVerifyRequest,
    Passkey,
    PasskeyDelete,
    PasskeyLoginRequest,
    PasskeyRegistrationFinish,
    PasskeyRegistrationOptions,
    PasskeyRegistrationStart,
    RecoveryCodesResponse,
    PasswordChangeRequest,
    PasswordReset,
    PasswordResetRequest,
    RefreshRequest,
    TokenResponse,
)
from backend.core import local_auth
from backend.core.auth import CurrentUser
from backend.core.config import settings
from backend.core.notifier import get_notifier
from backend.core.passwords import PasswordPolicyError
from backend.core.rate_limit import get_limiter
from backend.db.database import iso_timestamp
from backend.db.local_accounts import normalize_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

REFRESH_COOKIE = "bi_refresh"
COOKIE_PATH = "/api/v1/auth"
CSRF_HEADER = "X-Requested-With"

Anonymous = Annotated[None, Depends(require_anonymous())]
LocalUserDep = Annotated[CurrentUser, Depends(require_local_identity())]


# --------------------------------------------------------------------------- guards


def require_local_auth() -> None:
    if not settings.local_auth_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def csrf_guard(request: Request) -> None:
    """Refuse cross-site form posts and requests from origins outside CORS_ORIGINS."""
    if not request.headers.get(CSRF_HEADER, "").strip():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Missing {CSRF_HEADER} header.")
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request refused.")
    origin = request.headers.get("origin")
    if origin is not None:
        allowed = {_origin_of(o) for o in settings.CORS_ORIGINS} | {_origin_of(str(request.base_url))}
        if origin.lower() not in allowed:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin not allowed.")


GUARDS = [Depends(require_local_auth), Depends(csrf_guard)]


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def enforce_limit(scope: str, per_minute: int, key: str) -> None:
    """429 with Retry-After when `key` exceeded `per_minute` in `scope` (RATE_LIMIT_ENABLED)."""
    if not settings.RATE_LIMIT_ENABLED or per_minute <= 0:
        return
    retry_after = get_limiter(scope, per_minute).acquire(key)
    if retry_after > 0:
        logger.warning("Rate limit exceeded for scope %s.", scope)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please wait before retrying.",
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
        )


def _limit_ip(request: Request) -> str:
    ip = client_ip(request)
    enforce_limit("auth_ip", settings.RATE_LIMIT_AUTH_PER_IP_PER_MINUTE, ip)
    return ip


def _check_delivery(delivery: str) -> None:
    if delivery == "body" and not settings.LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Refresh tokens are delivered by cookie only.")


# --------------------------------------------------------------------------- responses


def set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=settings.LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS,
        path=COOKIE_PATH,
        secure=settings.LOCAL_AUTH_REFRESH_COOKIE_SECURE,
        httponly=True,
        samesite="strict",
    )


def clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        REFRESH_COOKIE,
        path=COOKIE_PATH,
        secure=settings.LOCAL_AUTH_REFRESH_COOKIE_SECURE,
        httponly=True,
        samesite="strict",
    )


def token_response(response: Response, session: local_auth.Session, delivery: Literal["cookie", "body"]) -> TokenResponse:
    body_token = None
    if delivery == "body":
        body_token = session.refresh_token
    else:
        set_refresh_cookie(response, session.refresh_token)
    return TokenResponse(
        access_token=session.access_token,
        expires_in=session.expires_in,
        refresh_expires_in=session.refresh_expires_in,
        refresh_token=body_token,
        user=LocalUser(id=str(session.user_id), email=session.email, display_name=session.display_name),
        tenants=[TenantSummary(id=str(t["id"]), slug=str(t["slug"])) for t in session.tenants],
        amr=list(session.amr),
        mfa_enrollment_required=session.mfa_enrollment_required,
    )


def challenge_response(challenge: local_auth.MfaChallenge) -> MfaChallengeResponse:
    return MfaChallengeResponse(
        mfa_token=challenge.mfa_token,
        expires_in=challenge.expires_in,
        methods=challenge.methods,
        webauthn_options=challenge.webauthn_options,
    )


def _send_sign_in_notice(background: BackgroundTasks, session: local_auth.Session) -> None:
    """Email the "new sign-in" notice after the response (never blocks or fails the sign-in)."""
    if session.sign_in_notice is not None:
        background.add_task(get_notifier().send, session.sign_in_notice)


def _login_audit(conn: RequestConnection, session: local_auth.Session, ip: str) -> None:
    local_auth.audit_for_user(
        conn,
        session.user_id,
        "auth.login",
        details={"ip": ip, "session_id": str(session.session_id), "amr": list(session.amr)},
        tenants=[{"tenant_id": t["id"], "slug": t["slug"]} for t in session.tenants],
    )


def _refresh_token_of(request: Request, payload: RefreshRequest | None) -> tuple[str | None, Literal["cookie", "body"]]:
    if payload is not None and payload.refresh_token:
        _check_delivery("body")
        return payload.refresh_token, "body"
    return request.cookies.get(REFRESH_COOKIE), "cookie"


def _policy_error(exc: PasswordPolicyError) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


# --------------------------------------------------------------------------- routes


@router.get("/config", response_model=AuthConfig)
def get_auth_config(_: Anonymous) -> AuthConfig:
    """Sign-in methods accepted by the API (the SPA shows a password form when local is on)."""
    delivery: list[Literal["cookie", "body"]] = ["cookie"]
    if settings.LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN:
        delivery.append("body")
    return AuthConfig(
        auth_enabled=settings.AUTH_ENABLED,
        oidc_enabled=settings.oidc_enabled,
        local_auth_enabled=settings.local_auth_enabled,
        refresh_token_delivery=delivery,
        mfa_methods=(
            [*local_auth.MFA_METHODS, *([local_auth.PASSKEY_METHOD] if local_auth.passkeys_enabled() else [])]
            if settings.local_auth_enabled
            else []
        ),
    )


@router.post("/login", response_model=TokenResponse | MfaChallengeResponse, dependencies=GUARDS)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    conn: RequestConnection,
    _: Anonymous,
) -> TokenResponse | MfaChallengeResponse:
    """Email + password → access token (+ refresh cookie), or an MFA challenge when the account
    has a second factor (no token before `/login/mfa`). Any failure: 401, same message."""
    _check_delivery(payload.token_delivery)
    ip = _limit_ip(request)
    email = normalize_email(payload.email)
    enforce_limit("login", settings.RATE_LIMIT_LOGIN_PER_MINUTE, f"{ip}|{email}")
    try:
        session = local_auth.login(conn, email, payload.password)
    except local_auth.InvalidCredentialsError as exc:
        if exc.user_id is not None:
            local_auth.audit_for_user(
                conn, exc.user_id, "auth.login", outcome="denied", details={"reason": exc.reason, "ip": ip}
            )
        else:
            logger.info("Local login failed for an unknown account.")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    if isinstance(session, local_auth.MfaChallenge):
        local_auth.audit_for_user(conn, session.user_id, "auth.mfa_challenge", details={"ip": ip})
        return challenge_response(session)
    _login_audit(conn, session, ip)
    _send_sign_in_notice(background, session)
    return token_response(response, session, payload.token_delivery)


def _second_factor_failure(conn: RequestConnection, exc: local_auth.SecondFactorError, action: str, ip: str) -> HTTPException:
    if exc.user_id is not None:
        local_auth.audit_for_user(conn, exc.user_id, action, outcome="denied", details={"reason": exc.reason, "ip": ip})
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))


@router.post("/login/mfa", response_model=TokenResponse, dependencies=GUARDS)
def login_mfa(
    payload: MfaVerifyRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    conn: RequestConnection,
    _: Anonymous,
) -> TokenResponse:
    """Second login step: the challenge token + a TOTP or recovery code → access token.

    `401 Invalid verification code.` for a wrong, replayed or used code and for an unknown,
    expired or spent challenge (LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS); restart at `/login` then.
    """
    _check_delivery(payload.token_delivery)
    ip = _limit_ip(request)
    try:
        session = local_auth.verify_mfa_login(
            conn,
            payload.mfa_token,
            payload.code,
            # Per account, whatever the challenge or client: bounds guessing across challenges.
            before_check=lambda user_id: enforce_limit(
                "mfa_verify", settings.RATE_LIMIT_LOGIN_PER_MINUTE, str(user_id)
            ),
        )
    except local_auth.SecondFactorError as exc:
        raise _second_factor_failure(conn, exc, "auth.mfa_verify", ip) from exc
    _login_audit(conn, session, ip)
    _send_sign_in_notice(background, session)
    return token_response(response, session, payload.token_delivery)


@router.post("/login/webauthn", response_model=TokenResponse, dependencies=GUARDS)
def login_webauthn(
    payload: PasskeyLoginRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    conn: RequestConnection,
    _: Anonymous,
) -> TokenResponse:
    """Second login step with a passkey: the challenge token + the assertion of
    `navigator.credentials.get(webauthn_options)` → access token. Same failures, attempt limits
    and lockout as `/login/mfa` (`401 Invalid verification code.`)."""
    _check_delivery(payload.token_delivery)
    ip = _limit_ip(request)
    try:
        session = local_auth.verify_passkey_login(
            conn,
            payload.mfa_token,
            payload.credential,
            before_check=lambda user_id: enforce_limit(
                "mfa_verify", settings.RATE_LIMIT_LOGIN_PER_MINUTE, str(user_id)
            ),
        )
    except local_auth.SecondFactorError as exc:
        raise _second_factor_failure(conn, exc, "auth.mfa_verify", ip) from exc
    _login_audit(conn, session, ip)
    _send_sign_in_notice(background, session)
    return token_response(response, session, payload.token_delivery)


@router.post("/refresh", response_model=TokenResponse, dependencies=GUARDS)
def refresh(
    request: Request,
    response: Response,
    conn: RequestConnection,
    _: Anonymous,
    payload: RefreshRequest | None = None,
) -> TokenResponse:
    """Rotate the refresh token (cookie, or body for non-browser clients) → new access token.

    A refresh token that was already rotated revokes its whole session (reuse detection).
    """
    _limit_ip(request)
    token, delivery = _refresh_token_of(request, payload)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired refresh token.")
    try:
        session = local_auth.refresh(conn, token)
    except local_auth.RefreshError as exc:
        if isinstance(exc, local_auth.RefreshReuseError) and exc.user_id is not None:
            logger.warning("Refresh token reuse detected: session %s revoked.", exc.family_id)
            local_auth.audit_for_user(
                conn,
                exc.user_id,
                "auth.refresh_reuse",
                outcome="denied",
                details={"session_id": str(exc.family_id), "ip": client_ip(request)},
            )
        failure = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
        if delivery == "cookie":
            # HTTPException responses do not carry `response`'s cookies: set the header here.
            failure.headers = {"Set-Cookie": _expired_cookie_header()}
        raise failure from exc
    return token_response(response, session, delivery)


def _expired_cookie_header() -> str:
    cleared = Response()
    clear_refresh_cookie(cleared)
    return cleared.headers["set-cookie"]


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, dependencies=GUARDS)
def logout(
    request: Request,
    response: Response,
    conn: RequestConnection,
    _: Anonymous,
    payload: RefreshRequest | None = None,
) -> None:
    """Revoke the session of the refresh token (its access tokens stop working too). Always 204."""
    _limit_ip(request)
    token, delivery = _refresh_token_of(request, payload)
    if token:
        ended = local_auth.logout(conn, token)
        if ended is not None:
            user_id, session_id = ended
            local_auth.audit_for_user(
                conn, user_id, "auth.logout", details={"session_id": str(session_id), "ip": client_ip(request)}
            )
    if delivery == "cookie":
        clear_refresh_cookie(response)


@router.post("/password/change", response_model=TokenResponse, dependencies=GUARDS)
def change_password(
    payload: PasswordChangeRequest, request: Request, response: Response, conn: RequestConnection, user: LocalUserDep
) -> TokenResponse:
    """Change the password of the signed-in local account. Ends every session and opens a new one."""
    _check_delivery(payload.token_delivery)
    _limit_ip(request)
    enforce_limit("password_change", settings.RATE_LIMIT_LOGIN_PER_MINUTE, user.sub)
    user_id = UUID(user.sub)
    try:
        session = local_auth.change_password(
            conn, user_id, payload.current_password, payload.new_password, amr=_amr_of(user)
        )
    except PasswordPolicyError as exc:
        raise _policy_error(exc) from exc
    except local_auth.LocalAccountError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.password_change", outcome="denied", details={"ip": client_ip(request)})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(conn, user_id, "auth.password_change", details={"ip": client_ip(request)})
    return token_response(response, session, payload.token_delivery)


@router.post("/password/reset-request", status_code=status.HTTP_202_ACCEPTED, dependencies=GUARDS)
def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    background: BackgroundTasks,
    conn: RequestConnection,
    _: Anonymous,
) -> dict[str, str]:
    """Send a one-time reset link if the email has a local account. Always 202 (no enumeration)."""
    ip = _limit_ip(request)
    email = normalize_email(payload.email)
    enforce_limit("password_reset_request", settings.RATE_LIMIT_LOGIN_PER_MINUTE, f"{ip}|{email}")
    result = local_auth.request_password_reset(conn, email)
    if result is not None:
        notification, user_id = result
        # Delivered after the response: its timing does not reveal whether the account exists.
        background.add_task(get_notifier().send, notification)
        local_auth.audit_for_user(conn, user_id, "auth.password_reset_request", details={"ip": ip})
    return {"detail": "If a local account exists for this email, a reset link has been sent."}


@router.post("/password/reset", status_code=status.HTTP_204_NO_CONTENT, dependencies=GUARDS)
def reset_password(payload: PasswordReset, request: Request, conn: RequestConnection, _: Anonymous) -> None:
    """Set a new password with a reset token (single use, expiring). Ends every session."""
    ip = _limit_ip(request)
    try:
        user_id = local_auth.reset_password(conn, payload.token, payload.new_password)
    except PasswordPolicyError as exc:
        raise _policy_error(exc) from exc
    except local_auth.InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(conn, user_id, "auth.password_reset", details={"ip": ip})


@router.post("/invitations/accept", response_model=TokenResponse | MfaChallengeResponse, dependencies=GUARDS)
def accept_invitation(
    payload: InvitationAccept, request: Request, response: Response, conn: RequestConnection, _: Anonymous
) -> TokenResponse | MfaChallengeResponse:
    """Accept an invitation: new email → creates the account with `password`; existing local
    account → `password` must be its current password. Signs the user in (an account with MFA
    gets an MFA challenge to complete at `/login/mfa`)."""
    _check_delivery(payload.token_delivery)
    _limit_ip(request)
    try:
        session = local_auth.accept_invitation(conn, payload.token, payload.password, payload.display_name)
    except PasswordPolicyError as exc:
        raise _policy_error(exc) from exc
    except local_auth.InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if isinstance(session, local_auth.MfaChallenge):
        return challenge_response(session)
    return token_response(response, session, payload.token_delivery)


# --------------------------------------------------------------------------- MFA (signed in)


def _amr_of(user: CurrentUser) -> list[str]:
    amr = user.claims.get("amr")
    return [str(method) for method in amr] if isinstance(amr, list) else []


def _limit_mfa_change(request: Request, user: CurrentUser) -> str:
    ip = _limit_ip(request)
    enforce_limit("mfa_manage", settings.RATE_LIMIT_LOGIN_PER_MINUTE, user.sub)
    return ip


@router.get("/mfa", response_model=MfaStatus, dependencies=[Depends(require_local_auth)])
def get_mfa_status(conn: RequestConnection, user: LocalUserDep) -> MfaStatus:
    """Second-factor state of the signed-in local account and the tenants that require one."""
    return MfaStatus(**local_auth.mfa_status(conn, UUID(user.sub), _amr_of(user)))


@router.post("/mfa/enroll", response_model=MfaEnrollResponse, dependencies=GUARDS)
def enroll_mfa(payload: MfaEnrollRequest, request: Request, conn: RequestConnection, user: LocalUserDep) -> MfaEnrollResponse:
    """Start a TOTP enrolment (current password required). The secret is returned once; MFA is
    not active until `/mfa/enroll/confirm`. Restarting replaces a pending secret."""
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        enrollment = local_auth.begin_mfa_enrollment(conn, user_id, payload.password)
    except local_auth.MfaStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except local_auth.LocalAccountError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.mfa_enroll", outcome="denied", details={"reason": "password", "ip": ip})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(conn, user_id, "auth.mfa_enroll", details={"ip": ip, "step": "started"})
    return MfaEnrollResponse(secret=enrollment.secret, otpauth_uri=enrollment.otpauth_uri)


@router.post("/mfa/enroll/confirm", response_model=MfaConfirmResponse, dependencies=GUARDS)
def confirm_mfa(
    payload: MfaConfirmRequest, request: Request, response: Response, conn: RequestConnection, user: LocalUserDep
) -> MfaConfirmResponse:
    """Activate MFA with a code from the app: returns the recovery codes (once) and a new
    MFA-verified session; every other session of the user ends."""
    _check_delivery(payload.token_delivery)
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        session, codes = local_auth.confirm_mfa_enrollment(conn, user_id, payload.code)
    except local_auth.MfaStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except local_auth.SecondFactorError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.mfa_enroll", outcome="denied", details={"reason": exc.reason, "ip": ip})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(
        conn, user_id, "auth.mfa_enroll", details={"ip": ip, "step": "confirmed", "session_id": str(session.session_id)}
    )
    token = token_response(response, session, payload.token_delivery)
    return MfaConfirmResponse(**token.model_dump(), recovery_codes=codes)


@router.post("/mfa/disable", response_model=TokenResponse, dependencies=GUARDS)
def disable_mfa(
    payload: MfaDisableRequest, request: Request, response: Response, conn: RequestConnection, user: LocalUserDep
) -> TokenResponse:
    """Turn MFA off: current password + a TOTP or recovery code. Ends every session, opens a new one."""
    _check_delivery(payload.token_delivery)
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        session = local_auth.disable_mfa(conn, user_id, payload.password, payload.code)
    except local_auth.MfaStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except local_auth.LocalAccountError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.mfa_disable", outcome="denied", details={"reason": "password", "ip": ip})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except local_auth.SecondFactorError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.mfa_disable", outcome="denied", details={"reason": exc.reason, "ip": ip})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(conn, user_id, "auth.mfa_disable", details={"ip": ip, "session_id": str(session.session_id)})
    return token_response(response, session, payload.token_delivery)


@router.post("/mfa/recovery-codes", response_model=RecoveryCodesResponse, dependencies=GUARDS)
def regenerate_recovery_codes(
    payload: MfaCodeRequest, request: Request, conn: RequestConnection, user: LocalUserDep
) -> RecoveryCodesResponse:
    """Replace the recovery codes (a current TOTP code is required); shown once."""
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        codes = local_auth.regenerate_recovery_codes(conn, user_id, payload.code)
    except local_auth.MfaStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except local_auth.SecondFactorError as exc:
        local_auth.audit_for_user(
            conn, user_id, "auth.mfa_recovery_codes", outcome="denied", details={"reason": exc.reason, "ip": ip}
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(conn, user_id, "auth.mfa_recovery_codes", details={"ip": ip})
    return RecoveryCodesResponse(recovery_codes=codes)


# --------------------------------------------------------------------------- passkeys (signed in)


def _to_passkey(row: dict[str, Any]) -> Passkey:
    return Passkey(
        id=str(row["id"]),
        name=row["name"],
        backed_up=bool(row["backed_up"]),
        transports=list(row["transports"] or []),
        created_at=iso_timestamp(row["created_at"]),
        last_used_at=iso_timestamp(row["last_used_at"]) or None,
    )


@router.get("/mfa/passkeys", response_model=list[Passkey], dependencies=[Depends(require_local_auth)])
def list_passkeys(conn: RequestConnection, user: LocalUserDep) -> list[Passkey]:
    """Passkeys of the signed-in local account (no key material)."""
    return [_to_passkey(row) for row in local_auth.list_passkeys(conn, UUID(user.sub))]


@router.post("/mfa/passkeys/register/options", response_model=PasskeyRegistrationOptions, dependencies=GUARDS)
def passkey_registration_options(
    payload: PasskeyRegistrationStart, request: Request, conn: RequestConnection, user: LocalUserDep
) -> PasskeyRegistrationOptions:
    """Start a passkey registration (current password required; TOTP must be enabled, `409`
    otherwise): options for `navigator.credentials.create()` and a token to send back."""
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        options, token = local_auth.begin_passkey_registration(conn, user_id, payload.password)
    except local_auth.MfaStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except local_auth.LocalAccountError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.passkey_register", outcome="denied", details={"reason": "password", "ip": ip})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return PasskeyRegistrationOptions(options=options, registration_token=token)


@router.post("/mfa/passkeys", response_model=Passkey, status_code=status.HTTP_201_CREATED, dependencies=GUARDS)
def register_passkey(
    payload: PasskeyRegistrationFinish, request: Request, conn: RequestConnection, user: LocalUserDep
) -> Passkey:
    """Finish a passkey registration with the attestation of `navigator.credentials.create()`."""
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        row = local_auth.finish_passkey_registration(
            conn, user_id, payload.registration_token, payload.credential, payload.name
        )
    except local_auth.MfaStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except local_auth.LocalAccountError as exc:
        local_auth.audit_for_user(
            conn, user_id, "auth.passkey_register", outcome="denied", details={"reason": "attestation", "ip": ip}
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    local_auth.audit_for_user(conn, user_id, "auth.passkey_register", details={"ip": ip, "passkey_id": str(row["id"])})
    return _to_passkey(row)


@router.delete("/mfa/passkeys/{passkey_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=GUARDS)
def delete_passkey(
    passkey_id: str, payload: PasskeyDelete, request: Request, conn: RequestConnection, user: LocalUserDep
) -> None:
    """Remove one passkey (current password required). `404` when unknown or someone else's."""
    ip = _limit_mfa_change(request, user)
    user_id = UUID(user.sub)
    try:
        parsed = UUID(passkey_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found.") from exc
    try:
        removed = local_auth.delete_passkey(conn, user_id, parsed, payload.password)
    except local_auth.LocalAccountError as exc:
        local_auth.audit_for_user(conn, user_id, "auth.passkey_delete", outcome="denied", details={"reason": "password", "ip": ip})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found.")
    local_auth.audit_for_user(conn, user_id, "auth.passkey_delete", details={"ip": ip, "passkey_id": str(parsed)})
