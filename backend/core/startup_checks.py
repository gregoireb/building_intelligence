"""Fail-fast security checks run at application startup.

In `dev` and `test` environments the checks only log warnings. In any other environment
(`staging`, `prod`) an insecure configuration stops the process before it serves traffic.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from psycopg.conninfo import conninfo_to_dict

from backend.core.config import Settings

logger = logging.getLogger(__name__)

# Passwords that ship in .env.example / docker-compose.yml or are trivially guessable.
WEAK_PASSWORDS = frozenset(
    {"", "building", "postgres", "password", "admin", "root", "changeme", "secret", "test"}
)
MIN_DB_PASSWORD_LENGTH = 12
_LOCAL_ORIGIN_MARKERS = ("localhost", "127.0.0.1", "0.0.0.0")


class InsecureConfigurationError(RuntimeError):
    """Raised when a deployed environment starts with an insecure configuration."""


def _database_password(database_url: str) -> str:
    try:
        return str(conninfo_to_dict(database_url).get("password") or "")
    except Exception:  # noqa: BLE001 - an unparsable URL fails later at connect time
        return ""


def find_security_problems(config: Settings) -> list[str]:
    """Return human-readable problems with the security-relevant settings (no secret values)."""
    problems: list[str] = []
    if not config.AUTH_ENABLED:
        problems.append(
            "AUTH_ENABLED must be true (development mode: every request would run as the dev user "
            f"in tenant '{config.AUTH_DEV_TENANT}'; only allowed with ENVIRONMENT=dev or test)."
        )

    if config.AUTH_ENFORCEMENT != "enforce":
        problems.append(
            f"AUTH_ENFORCEMENT must be 'enforce' (got '{config.AUTH_ENFORCEMENT}': permission denials "
            "would only be logged or not checked at all)."
        )

    password = _database_password(config.DATABASE_URL)
    if password.lower() in WEAK_PASSWORDS or len(password) < MIN_DB_PASSWORD_LENGTH:
        problems.append(
            "DATABASE_URL uses a default or weak password "
            f"(use a random secret of at least {MIN_DB_PASSWORD_LENGTH} characters)."
        )

    if "*" in config.CORS_ORIGINS:
        problems.append("CORS_ORIGINS must list explicit origins, not '*'.")
    elif any(marker in origin for origin in config.CORS_ORIGINS for marker in _LOCAL_ORIGIN_MARKERS):
        problems.append("CORS_ORIGINS must not contain localhost origins.")

    if config.AUTH_ENABLED and config.OIDC_ISSUER_URL.startswith("http://"):
        problems.append("OIDC_ISSUER_URL must use https.")
    if config.LOCAL_AUTH_ENABLED:
        problems.extend(_local_auth_problems(config))
    if config.RATE_LIMIT_ENABLED and config.RATE_LIMIT_STORE == "memory" and config.API_INSTANCES > 1:
        problems.append(
            f"RATE_LIMIT_STORE must be 'redis' with API_INSTANCES={config.API_INSTANCES}: the memory "
            "store is per process, so every rate limit would be multiplied by the instance count."
        )
    if config.UPLOAD_SCAN != "none" and config.UPLOAD_SCAN_ON_ERROR == "accept":
        problems.append(
            "UPLOAD_SCAN_ON_ERROR must not be 'accept': uploads would be stored unscanned whenever "
            "the malware scanner is down (use 'auto' or 'reject')."
        )
    return problems


MAX_ACCESS_TOKEN_TTL_SECONDS = 900


def _local_auth_problems(config: Settings) -> list[str]:
    problems: list[str] = []
    if not config.LOCAL_AUTH_SIGNING_KEY_FILE and not config.LOCAL_AUTH_SIGNING_KEY.strip():
        problems.append(
            "LOCAL_AUTH_SIGNING_KEY_FILE (or LOCAL_AUTH_SIGNING_KEY) must be set: an ephemeral key "
            "invalidates sessions at every restart and differs between workers."
        )
    if not config.LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE and not config.LOCAL_AUTH_MFA_ENCRYPTION_KEY.strip():
        problems.append(
            "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE (or LOCAL_AUTH_MFA_ENCRYPTION_KEY) must be set: TOTP "
            "secrets are encrypted at rest with it (an ephemeral key loses every enrolled factor at restart)."
        )
    if not config.LOCAL_AUTH_ISSUER.startswith("https://"):
        problems.append("LOCAL_AUTH_ISSUER must be an https URL (the API's public base URL).")
    if not config.LOCAL_AUTH_REFRESH_COOKIE_SECURE:
        problems.append("LOCAL_AUTH_REFRESH_COOKIE_SECURE must be true (refresh cookie over https only).")
    if config.LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS > MAX_ACCESS_TOKEN_TTL_SECONDS:
        problems.append(
            f"LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS must be at most {MAX_ACCESS_TOKEN_TTL_SECONDS} "
            "(short-lived access tokens; sessions continue through the refresh token)."
        )
    if config.LOCAL_AUTH_PASSWORD_MIN_LENGTH < 12:
        problems.append("LOCAL_AUTH_PASSWORD_MIN_LENGTH must be at least 12.")
    if config.LOCAL_AUTH_LOCKOUT_THRESHOLD <= 0 and not config.RATE_LIMIT_ENABLED:
        problems.append("Local accounts need a lockout (LOCAL_AUTH_LOCKOUT_THRESHOLD) or rate limits.")
    if config.LOCAL_AUTH_NOTIFIER == "console":
        problems.append(
            "LOCAL_AUTH_NOTIFIER must be 'smtp' (or 'none' to disable delivery explicitly): 'console' "
            "writes one-time invitation and password-reset links to the server's stderr."
        )
    if config.LOCAL_AUTH_NOTIFIER == "smtp" and config.SMTP_TLS == "none":
        problems.append("SMTP_TLS must be 'starttls' or 'ssl': one-time links must not cross the network in clear.")
    return problems


def security_warnings(config: Settings) -> list[str]:
    """Settings tolerated in staging/prod but worth a warning."""
    warnings: list[str] = []
    if config.LOCAL_AUTH_ENABLED and config.LOCAL_AUTH_NOTIFIER == "none":
        warnings.append(
            "LOCAL_AUTH_NOTIFIER=none: invitation and password-reset links are not delivered "
            "(use `python -m backend.tenants add-local-user` to bootstrap accounts)."
        )
    if config.LOCAL_AUTH_ENABLED and config.AUTH_PURGE_INTERVAL_SECONDS == 0:
        warnings.append(
            "AUTH_PURGE_INTERVAL_SECONDS=0: schedule `python -m backend.auth_maintenance purge` "
            "to delete expired sessions and used tokens."
        )
    warnings.extend(_rate_limit_warnings(config))
    if config.UPLOAD_SCAN == "none":
        warnings.append("UPLOAD_SCAN=none: uploads are not scanned for malware (set UPLOAD_SCAN=clamav).")
    if not config.PARSER_SANDBOX_ENABLED:
        warnings.append(
            "PARSER_SANDBOX_ENABLED=false: untrusted PDF/IFC files are parsed inside the API process "
            "without resource limits."
        )
    return warnings


def _rate_limit_warnings(config: Settings) -> list[str]:
    if not config.RATE_LIMIT_ENABLED:
        return []
    if config.RATE_LIMIT_STORE == "memory":
        return [
            "RATE_LIMIT_STORE=memory keeps rate limits per process; use RATE_LIMIT_STORE=redis and "
            "set API_INSTANCES as soon as more than one worker or replica serves traffic."
        ]
    warnings: list[str] = []
    if config.LOCAL_AUTH_ENABLED and config.RATE_LIMIT_ON_STORE_ERROR == "open":
        warnings.append(
            "RATE_LIMIT_ON_STORE_ERROR=open lifts the login rate limits while Redis is down; "
            "'auto' fails closed on the auth endpoints."
        )
    url = config.REDIS_URL
    try:
        parsed = urlsplit(url)
        has_password = bool(parsed.password)
    except ValueError:
        has_password = False
    if not url.startswith("unix://") and not has_password:
        warnings.append("REDIS_URL has no password; require AUTH (or an ACL user) on the Redis server.")
    return warnings


def enforce_security_baseline(config: Settings) -> None:
    """Raise InsecureConfigurationError in staging/prod; only warn in dev/test."""
    problems = find_security_problems(config)
    if config.is_strict_environment:
        if problems:
            details = "; ".join(problems)
            msg = f"Refusing to start with ENVIRONMENT={config.ENVIRONMENT}: {details}"
            raise InsecureConfigurationError(msg)
        if not config.HSTS_ENABLED:
            # Not fatal: the TLS-terminating proxy may already send Strict-Transport-Security.
            logger.warning("HSTS_ENABLED is false; make sure the TLS proxy sends HSTS.")
        for warning in security_warnings(config):
            logger.warning(warning)
        return
    for problem in problems:
        logger.warning("Insecure setting tolerated in ENVIRONMENT=%s: %s", config.ENVIRONMENT, problem)
