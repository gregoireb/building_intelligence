"""Password hashing (argon2id) and policy of local accounts."""

from __future__ import annotations

import hashlib
import io

import pytest

from backend.core import passwords
from backend.core.config import settings
from backend.core.passwords import (
    PasswordPolicyError,
    check_password_policy,
    dummy_verify,
    hash_password,
    needs_rehash,
    verify_password,
)


@pytest.fixture(autouse=True)
def _cheap_argon2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_TIME_COST", 1)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_MEMORY_KIB", 8192)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_PARALLELISM", 1)


def test_hash_is_argon2id_salted_and_verifies() -> None:
    first, second = hash_password("correct horse battery"), hash_password("correct horse battery")
    assert first.startswith("$argon2id$v=19$m=8192,t=1,p=1$")
    assert first != second  # random salt
    assert verify_password(first, "correct horse battery")
    assert not verify_password(first, "correct horse batterY")
    assert not verify_password("not a hash", "correct horse battery")


def test_passwords_are_nfkc_normalized() -> None:
    # "ﬁ" (U+FB01 ligature) and "fi" are the same password after NFKC.
    assert verify_password(hash_password("ﬁne password here"), "fine password here")


def test_needs_rehash_when_parameters_change(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = hash_password("correct horse battery")
    assert not needs_rehash(stored)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_TIME_COST", 2)
    assert needs_rehash(stored)
    assert verify_password(stored, "correct horse battery")  # old hashes keep working
    assert needs_rehash("garbage")


def test_dummy_verify_runs_one_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = passwords.verify_password
    monkeypatch.setattr(passwords, "verify_password", lambda h, p: calls.append(h) or real(h, p))
    dummy_verify("whatever password")
    assert len(calls) == 1 and calls[0].startswith("$argon2id$")


@pytest.mark.parametrize(
    ("password", "message"),
    [
        ("short pass", "at least 12"),
        ("x" * 129, "at most 128"),
        ("password1234", "too common"),
        ("aaaabbbbaaaa", "too common"),
        ("ada.lovelace@example.com", "email"),
        ("ada.lovelace", "email"),
    ],
)
def test_policy_rejects(password: str, message: str) -> None:
    with pytest.raises(PasswordPolicyError, match=message):
        check_password_policy(password, email="Ada.Lovelace@example.com")


def test_policy_accepts_a_long_passphrase() -> None:
    check_password_policy("four random words here", email="ada@example.com")


def test_breached_password_check_uses_k_anonymity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_BREACHED_PASSWORD_CHECK", True)
    digest = hashlib.sha1(b"four random words here", usedforsecurity=False).hexdigest().upper()
    requested: list[str] = []

    def _fake_urlopen(request, timeout):  # noqa: ANN001, ANN202
        requested.append(request.full_url)
        return io.BytesIO(f"0000000000000000000000000000000000A:3\r\n{digest[5:]}:42\r\n".encode())

    monkeypatch.setattr(passwords.urllib.request, "urlopen", _fake_urlopen)
    with pytest.raises(PasswordPolicyError, match="breach"):
        check_password_policy("four random words here")
    # Only the 5-character prefix of the SHA-1 leaves the server.
    assert requested == [settings.LOCAL_AUTH_BREACHED_PASSWORD_API_URL + digest[:5]]


def test_breached_password_check_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LOCAL_AUTH_BREACHED_PASSWORD_CHECK", True)

    def _down(request, timeout):  # noqa: ANN001, ANN202
        raise OSError("unreachable")

    monkeypatch.setattr(passwords.urllib.request, "urlopen", _down)
    check_password_policy("four random words here")
