"""Fail-fast security checks run at application startup.

In `dev` and `test` environments the checks only log warnings. In any other environment
(`staging`, `prod`) an insecure configuration stops the process before it serves traffic.
"""

from __future__ import annotations

import logging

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
    return problems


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
        return
    for problem in problems:
        logger.warning("Insecure setting tolerated in ENVIRONMENT=%s: %s", config.ENVIRONMENT, problem)
