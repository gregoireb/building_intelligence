"""TOTP second factor of local accounts: secret encryption, RFC 6238 codes, recovery codes.

No database access here (see `backend.db.local_accounts` and `backend.core.local_auth`).

- TOTP: RFC 6238 with the authenticator-app defaults (HMAC-SHA1, 6 digits, 30-second steps;
  `pyotp` computes the codes). `match_totp` returns the matched *time step* so the caller can
  refuse a step that was already used (replay protection, `local_auth_mfa_use_step`).
- Secrets are 160-bit random (RFC 4226 recommendation) and stored AES-256-GCM encrypted:
  `v1.<key id>.<base64url(nonce || ciphertext || tag)>`, the user id as associated data (a
  ciphertext copied to another user's row does not decrypt). The key id is the first 8 bytes of
  the key's SHA-256 (hex), so previous keys keep decrypting during a rotation.
- Recovery codes: 16 characters from a 30-symbol alphabet without ambiguous characters
  (~78 bits), shown once as `xxxx-xxxx-xxxx-xxxx`; only their SHA-256 is stored (high entropy,
  like the other opaque tokens).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pyotp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from backend.core.config import settings

logger = logging.getLogger(__name__)

TOTP_DIGITS = 6
TOTP_PERIOD = 30
CIPHERTEXT_VERSION = "v1"
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no i, l, o, 0, 1
RECOVERY_GROUPS, RECOVERY_GROUP_LENGTH = 4, 4


class MfaKeyError(RuntimeError):
    """The MFA encryption key is missing or unusable."""


class SecretDecryptionError(RuntimeError):
    """A stored secret cannot be decrypted (unknown key id, tampered or wrong user)."""


# --------------------------------------------------------------------------- encryption keys


def _decode_key(value: str, source: str) -> bytes:
    text = value.strip()
    padded = text + "=" * (-len(text) % 4)
    try:
        key = base64.urlsafe_b64decode(padded.replace("+", "-").replace("/", "_"))
    except (binascii.Error, ValueError) as exc:
        raise MfaKeyError(f"{source} is not valid base64.") from exc
    if len(key) != 32:
        raise MfaKeyError(f"{source} must decode to 32 bytes (AES-256).")
    return key


def key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


@dataclass(frozen=True)
class MfaKeyRing:
    current: bytes
    keys: dict[str, bytes]  # by key id, current included
    ephemeral: bool = False

    @property
    def current_id(self) -> str:
        return key_id(self.current)


def build_mfa_keyring() -> MfaKeyRing:
    """Load the encryption keys from settings (ephemeral in dev/test when none is set)."""
    ephemeral = False
    if settings.LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE:
        try:
            text = Path(settings.LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE).read_text(encoding="utf-8")
        except OSError as exc:
            raise MfaKeyError(
                f"Cannot read LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE ({exc.strerror})."
            ) from exc
        current = _decode_key(text, "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE")
    elif settings.LOCAL_AUTH_MFA_ENCRYPTION_KEY.strip():
        current = _decode_key(
            settings.LOCAL_AUTH_MFA_ENCRYPTION_KEY, "LOCAL_AUTH_MFA_ENCRYPTION_KEY"
        )
    else:
        if settings.is_strict_environment:
            raise MfaKeyError(
                "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE (or LOCAL_AUTH_MFA_ENCRYPTION_KEY) is required."
            )
        logger.warning(
            "No LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE: TOTP secrets use an ephemeral key (enrolled "
            "authenticators stop working at restart; recovery codes still do)."
        )
        current = os.urandom(32)
        ephemeral = True
    keys = {key_id(current): current}
    for index, value in enumerate(settings.LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS):
        previous = _decode_key(value, f"LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS[{index}]")
        keys.setdefault(key_id(previous), previous)
    return MfaKeyRing(current=current, keys=keys, ephemeral=ephemeral)


_keyring: MfaKeyRing | None = None
_keyring_lock = threading.Lock()


def get_mfa_keyring() -> MfaKeyRing:
    global _keyring
    with _keyring_lock:
        if _keyring is None:
            _keyring = build_mfa_keyring()
        return _keyring


def reset_mfa_keyring(keyring: MfaKeyRing | None = None) -> None:
    """Drop the cached keys, or install `keyring` (tests)."""
    global _keyring
    with _keyring_lock:
        _keyring = keyring


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def seal(plaintext: bytes, associated_data: bytes) -> str:
    """AES-256-GCM with the current key: `v1.<key id>.<base64url(nonce || ciphertext || tag)>`."""
    keyring = get_mfa_keyring()
    nonce = os.urandom(12)
    sealed = AESGCM(keyring.current).encrypt(nonce, plaintext, associated_data)
    return f"{CIPHERTEXT_VERSION}.{keyring.current_id}.{_b64url(nonce + sealed)}"


def unseal(ciphertext: str, associated_data: bytes) -> tuple[bytes, bool]:
    """(plaintext, sealed with a previous key); SecretDecryptionError when it cannot be opened."""
    keyring = get_mfa_keyring()
    version, _, rest = ciphertext.partition(".")
    kid, _, payload = rest.partition(".")
    key = keyring.keys.get(kid)
    if version != CIPHERTEXT_VERSION or key is None:
        raise SecretDecryptionError("The secret was encrypted with an unknown key.")
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        plaintext = AESGCM(key).decrypt(raw[:12], raw[12:], associated_data)
    except (InvalidTag, binascii.Error, ValueError) as exc:
        raise SecretDecryptionError("The secret cannot be decrypted.") from exc
    return plaintext, kid != keyring.current_id


def encrypt_secret(secret: str, user_id: uuid.UUID) -> str:
    return seal(secret.encode("ascii"), user_id.bytes)


def decrypt_secret(ciphertext: str, user_id: uuid.UUID) -> tuple[str, bool]:
    """(secret, encrypted with a previous key) — the caller re-encrypts in the second case."""
    try:
        plaintext, previous = unseal(ciphertext, user_id.bytes)
        return plaintext.decode("ascii"), previous
    except UnicodeDecodeError as exc:
        raise SecretDecryptionError("The MFA secret cannot be decrypted.") from exc


# --------------------------------------------------------------------------- TOTP


def new_totp_secret() -> str:
    """160-bit random secret, base32 (what authenticator apps expect)."""
    return pyotp.random_base32(length=32)


def provisioning_uri(secret: str, account: str) -> str:
    """`otpauth://totp/...` URI for the QR code (SHA1, 6 digits, 30 s: universally supported)."""
    return pyotp.TOTP(secret, digits=TOTP_DIGITS, interval=TOTP_PERIOD).provisioning_uri(
        name=account, issuer_name=settings.LOCAL_AUTH_MFA_ISSUER_NAME
    )


def normalize_code(code: str) -> str:
    return "".join(ch for ch in (code or "") if not ch.isspace() and ch != "-")


def totp_at_step(secret: str, step: int) -> str:
    return pyotp.TOTP(secret, digits=TOTP_DIGITS, interval=TOTP_PERIOD).at(step * TOTP_PERIOD)


def _clock() -> float:
    """Current time for TOTP (a seam for tests)."""
    return time.time()


def current_step(now: float | None = None) -> int:
    return int((_clock() if now is None else now) // TOTP_PERIOD)


def match_totp(
    secret: str, code: str, *, now: float | None = None, window: int | None = None
) -> int | None:
    """The time step whose code equals `code` within ±`window` steps (newest first), else None.

    Every candidate is compared (constant time per candidate) so timing does not reveal which
    step matched.
    """
    candidate = normalize_code(code)
    if len(candidate) != TOTP_DIGITS or not candidate.isdigit():
        return None
    window = settings.LOCAL_AUTH_MFA_TOTP_VALID_WINDOW if window is None else window
    base = current_step(now)
    matched: int | None = None
    for step in range(base + window, base - window - 1, -1):
        if hmac.compare_digest(totp_at_step(secret, step), candidate) and matched is None:
            matched = step
    return matched


# --------------------------------------------------------------------------- recovery codes


def new_recovery_codes(count: int | None = None) -> list[str]:
    total = settings.LOCAL_AUTH_MFA_RECOVERY_CODE_COUNT if count is None else count
    codes = []
    for _ in range(total):
        chars = "".join(
            secrets.choice(RECOVERY_ALPHABET)
            for _ in range(RECOVERY_GROUPS * RECOVERY_GROUP_LENGTH)
        )
        groups = [
            chars[i : i + RECOVERY_GROUP_LENGTH]
            for i in range(0, len(chars), RECOVERY_GROUP_LENGTH)
        ]
        codes.append("-".join(groups))
    return codes


def recovery_code_hash(code: str) -> bytes:
    """SHA-256 of the normalized code (case, spaces and dashes ignored)."""
    return hashlib.sha256(normalize_code(code).lower().encode("utf-8")).digest()


def looks_like_recovery_code(code: str) -> bool:
    normalized = normalize_code(code).lower()
    return len(normalized) == RECOVERY_GROUPS * RECOVERY_GROUP_LENGTH and all(
        c in RECOVERY_ALPHABET for c in normalized
    )
