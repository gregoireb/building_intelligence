"""TOTP (RFC 6238), secret encryption and recovery codes of local-account MFA (ticket #209)."""

from __future__ import annotations

import base64
import os
import uuid
from pathlib import Path

import pytest

from backend.core import mfa
from backend.core.config import settings

# RFC 6238 appendix B: the SHA-1 seed is the ASCII string "12345678901234567890".
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode("ascii")


@pytest.fixture()
def keyring() -> mfa.MfaKeyRing:
    key = os.urandom(32)
    ring = mfa.MfaKeyRing(current=key, keys={mfa.key_id(key): key})
    mfa.reset_mfa_keyring(ring)
    yield ring
    mfa.reset_mfa_keyring()


@pytest.mark.parametrize(
    ("unix_time", "eight_digits"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1234567890, "89005924"),
        (20000000000, "65353130"),
    ],
)
def test_rfc6238_test_vectors(unix_time: int, eight_digits: str) -> None:
    # Authenticator apps use 6 digits: the RFC's 8-digit values modulo 10^6.
    assert mfa.totp_at_step(RFC_SECRET, unix_time // 30) == eight_digits[-6:]


def test_match_totp_returns_the_matched_step_within_the_window() -> None:
    now = 1111111109.0
    step = mfa.current_step(now)
    assert (
        mfa.match_totp(
            RFC_SECRET, mfa.totp_at_step(RFC_SECRET, step), now=now, window=1
        )
        == step
    )
    assert (
        mfa.match_totp(
            RFC_SECRET, mfa.totp_at_step(RFC_SECRET, step - 1), now=now, window=1
        )
        == step - 1
    )
    assert (
        mfa.match_totp(
            RFC_SECRET, mfa.totp_at_step(RFC_SECRET, step + 1), now=now, window=1
        )
        == step + 1
    )
    assert (
        mfa.match_totp(
            RFC_SECRET, mfa.totp_at_step(RFC_SECRET, step + 2), now=now, window=1
        )
        is None
    )
    assert (
        mfa.match_totp(
            RFC_SECRET, mfa.totp_at_step(RFC_SECRET, step - 1), now=now, window=0
        )
        is None
    )


@pytest.mark.parametrize("code", ["", "12345", "1234567", "abcdef", "08180a"])
def test_match_totp_rejects_malformed_codes(code: str) -> None:
    assert mfa.match_totp(RFC_SECRET, code, now=1111111109.0) is None


def test_match_totp_ignores_spaces() -> None:
    code = mfa.totp_at_step(RFC_SECRET, 37037036)
    assert (
        mfa.match_totp(RFC_SECRET, f"{code[:3]} {code[3:]}", now=1111111109.0, window=0)
        == 37037036
    )


def test_new_secret_and_provisioning_uri() -> None:
    secret = mfa.new_totp_secret()
    assert len(base64.b32decode(secret)) == 20  # 160 bits
    uri = mfa.provisioning_uri(secret, "ada@example.com")
    assert uri.startswith("otpauth://totp/") and f"secret={secret}" in uri
    assert "issuer=Building%20Intelligence" in uri and "ada%40example.com" in uri


def test_secret_encryption_roundtrip_and_binding(keyring: mfa.MfaKeyRing) -> None:
    user, other = uuid.uuid4(), uuid.uuid4()
    ciphertext = mfa.encrypt_secret("JBSWY3DPEHPK3PXP", user)
    assert (
        ciphertext.startswith(f"v1.{keyring.current_id}.")
        and "JBSWY3DPEHPK3PXP" not in ciphertext
    )
    assert mfa.encrypt_secret("JBSWY3DPEHPK3PXP", user) != ciphertext  # random nonce
    assert mfa.decrypt_secret(ciphertext, user) == ("JBSWY3DPEHPK3PXP", False)
    with pytest.raises(mfa.SecretDecryptionError):
        mfa.decrypt_secret(ciphertext, other)  # associated data = user id
    version, kid, payload = ciphertext.split(".")
    tampered = f"{version}.{kid}.{payload[:-2]}{'A' if payload[-2] != 'A' else 'B'}{payload[-1]}"
    with pytest.raises(mfa.SecretDecryptionError):
        mfa.decrypt_secret(tampered, user)
    with pytest.raises(mfa.SecretDecryptionError):
        mfa.decrypt_secret(f"v1.unknownkid.{payload}", user)


def test_previous_keys_decrypt_and_flag_reencryption(keyring: mfa.MfaKeyRing) -> None:
    user = uuid.uuid4()
    old_ciphertext = mfa.encrypt_secret("JBSWY3DPEHPK3PXP", user)
    new_key = os.urandom(32)
    mfa.reset_mfa_keyring(
        mfa.MfaKeyRing(
            current=new_key,
            keys={mfa.key_id(new_key): new_key, keyring.current_id: keyring.current},
        )
    )
    assert mfa.decrypt_secret(old_ciphertext, user) == ("JBSWY3DPEHPK3PXP", True)
    assert (
        mfa.decrypt_secret(mfa.encrypt_secret("JBSWY3DPEHPK3PXP", user), user)[1]
        is False
    )


def test_keyring_from_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key, previous = os.urandom(32), os.urandom(32)
    path = tmp_path / "mfa.key"
    path.write_text(base64.urlsafe_b64encode(key).decode() + "\n")
    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE", str(path))
    monkeypatch.setattr(
        settings,
        "LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS",
        [base64.b64encode(previous).decode()],
    )
    ring = mfa.build_mfa_keyring()
    assert (
        ring.current == key
        and set(ring.keys) == {mfa.key_id(key), mfa.key_id(previous)}
        and not ring.ephemeral
    )

    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE", "")
    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS", [])
    monkeypatch.setattr(
        settings,
        "LOCAL_AUTH_MFA_ENCRYPTION_KEY",
        base64.b64encode(os.urandom(16)).decode(),
    )
    with pytest.raises(mfa.MfaKeyError, match="32 bytes"):
        mfa.build_mfa_keyring()
    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_ENCRYPTION_KEY", "not base64 !!")
    with pytest.raises(mfa.MfaKeyError):
        mfa.build_mfa_keyring()
    monkeypatch.setattr(
        settings, "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE", str(tmp_path / "missing.key")
    )
    with pytest.raises(mfa.MfaKeyError, match="Cannot read"):
        mfa.build_mfa_keyring()


def test_keyring_is_ephemeral_in_dev_and_required_in_prod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE", "")
    monkeypatch.setattr(settings, "LOCAL_AUTH_MFA_ENCRYPTION_KEY", "")
    monkeypatch.setattr(settings, "ENVIRONMENT", "dev")
    assert mfa.build_mfa_keyring().ephemeral
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    with pytest.raises(mfa.MfaKeyError, match="required"):
        mfa.build_mfa_keyring()


def test_recovery_codes() -> None:
    codes = mfa.new_recovery_codes(10)
    assert len(set(codes)) == 10
    for code in codes:
        groups = code.split("-")
        assert len(groups) == 4 and all(len(g) == 4 for g in groups)
        assert set(code.replace("-", "")) <= set(mfa.RECOVERY_ALPHABET)
        assert mfa.looks_like_recovery_code(code)
    code = codes[0]
    assert mfa.recovery_code_hash(code) == mfa.recovery_code_hash(
        code.upper().replace("-", " ")
    )
    assert mfa.recovery_code_hash(code) != mfa.recovery_code_hash(codes[1])
    assert not mfa.looks_like_recovery_code("123456")
