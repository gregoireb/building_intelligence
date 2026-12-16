"""Password hashing (argon2id) and the password policy of local accounts.

- Hashes are argon2id PHC strings (`$argon2id$v=19$m=...,t=...,p=...$salt$hash`) computed by
  argon2-cffi with the LOCAL_AUTH_ARGON2_* parameters; `needs_rehash` tells when a stored hash
  uses older parameters (it is then upgraded at the next successful login).
- Passwords are NFKC-normalized before hashing and verifying (NIST SP 800-63B 5.1.1.2), so the
  same password typed on different keyboards matches.
- `dummy_verify` spends the time of one verification without a stored hash: the login path calls
  it for unknown emails and locked accounts so response times do not reveal which accounts exist.
- Policy: LOCAL_AUTH_PASSWORD_MIN_LENGTH..MAX_LENGTH characters, not a common password, not the
  email address, and optionally not in a public breach corpus (Have I Been Pwned range API).
"""

from __future__ import annotations

import hashlib
import logging
import unicodedata
import urllib.request
from functools import lru_cache

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from backend.core.config import settings

logger = logging.getLogger(__name__)

# A few of the most common passwords that satisfy a 12-character minimum; the breached-password
# check (when enabled) covers the long tail.
_COMMON_PASSWORDS = frozenset(
    {
        "123456789012",
        "1234567890123",
        "12345678901234",
        "qwertyuiop12",
        "qwertyuiopasdfgh",
        "password1234",
        "password12345",
        "passwordpassword",
        "aaaaaaaaaaaa",
        "abcdefghijkl",
        "abcd1234abcd",
        "iloveyou1234",
        "letmein12345",
        "welcome12345",
        "changeme1234",
        "administrator",
        "building1234",
        "motdepasse12",
    }
)


class PasswordPolicyError(ValueError):
    """The password does not meet the policy (the message is safe to return)."""


@lru_cache(maxsize=4)
def _hasher(time_cost: int, memory_kib: int, parallelism: int) -> PasswordHasher:
    return PasswordHasher(time_cost=time_cost, memory_cost=memory_kib, parallelism=parallelism, type=Type.ID)


def get_hasher() -> PasswordHasher:
    """The argon2id hasher for the current settings."""
    return _hasher(
        settings.LOCAL_AUTH_ARGON2_TIME_COST,
        settings.LOCAL_AUTH_ARGON2_MEMORY_KIB,
        settings.LOCAL_AUTH_ARGON2_PARALLELISM,
    )


def normalize_password(password: str) -> str:
    return unicodedata.normalize("NFKC", password)


def hash_password(password: str) -> str:
    """argon2id hash (PHC string) of a password."""
    return get_hasher().hash(normalize_password(password))


def verify_password(password_hash: str, password: str) -> bool:
    """Constant-time check of a password against a stored hash; False on any mismatch or bad hash."""
    try:
        return get_hasher().verify(password_hash, normalize_password(password))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """Whether the hash was computed with other parameters than the current settings."""
    try:
        return get_hasher().check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


@lru_cache(maxsize=4)
def _dummy_hash(time_cost: int, memory_kib: int, parallelism: int) -> str:
    return _hasher(time_cost, memory_kib, parallelism).hash("dummy password for timing equalization")


def dummy_verify(password: str) -> None:
    """Spend the time of one verification (unknown user, locked account): no timing oracle."""
    hash_ = _dummy_hash(
        settings.LOCAL_AUTH_ARGON2_TIME_COST,
        settings.LOCAL_AUTH_ARGON2_MEMORY_KIB,
        settings.LOCAL_AUTH_ARGON2_PARALLELISM,
    )
    verify_password(hash_, password)


def _is_breached(password: str) -> bool:
    """Have I Been Pwned range query (k-anonymity). Fails open: unreachable means not breached."""
    digest = hashlib.sha1(password.encode("utf-8"), usedforsecurity=False).hexdigest().upper()
    prefix, suffix = digest[:5], digest[5:]
    url = settings.LOCAL_AUTH_BREACHED_PASSWORD_API_URL + prefix
    request = urllib.request.Request(url, headers={"Add-Padding": "true", "User-Agent": "building-intelligence"})
    try:
        with urllib.request.urlopen(request, timeout=settings.OIDC_HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310
            body = response.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 - network problems must not block password changes
        logger.warning("Breached-password check unavailable (%s); skipped.", exc.__class__.__name__)
        return False
    for line in body.splitlines():
        candidate, _, count = line.strip().partition(":")
        if candidate == suffix and count.strip() not in {"", "0"}:
            return True
    return False


def check_password_policy(password: str, *, email: str | None = None) -> None:
    """Raise PasswordPolicyError when `password` is not acceptable for a local account."""
    normalized = normalize_password(password or "")
    minimum, maximum = settings.LOCAL_AUTH_PASSWORD_MIN_LENGTH, settings.LOCAL_AUTH_PASSWORD_MAX_LENGTH
    if len(normalized) < minimum:
        raise PasswordPolicyError(f"The password must have at least {minimum} characters.")
    if len(normalized) > maximum:
        raise PasswordPolicyError(f"The password must have at most {maximum} characters.")
    folded = normalized.casefold()
    if folded in _COMMON_PASSWORDS or len(set(folded)) < 4:
        raise PasswordPolicyError("This password is too common or too simple.")
    if email:
        address = email.strip().casefold()
        if folded == address or (len(address.split("@")[0]) >= 4 and folded == address.split("@")[0]):
            raise PasswordPolicyError("The password must not be your email address.")
    if settings.LOCAL_AUTH_BREACHED_PASSWORD_CHECK and _is_breached(normalized):
        raise PasswordPolicyError("This password appears in a public data breach: choose another one.")
