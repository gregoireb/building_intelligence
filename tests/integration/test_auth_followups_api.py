"""Local-account follow-ups: "new sign-in" security email, email retry queue."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage

import psycopg
import pytest

from backend import auth_maintenance
from backend.core import auth_housekeeping, notifier
from backend.core.config import settings
from backend.db.database import get_connection
from tests.integration.test_local_auth_api import CSRF, PASSWORD, Env, env  # noqa: F401 - fixture

OTHER_BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0", **CSRF}


def login_from(env: Env, email: str, password: str = PASSWORD, headers: dict[str, str] | None = None):  # noqa: ANN201, F811
    return env.client.post("/api/v1/auth/login", json={"email": email, "password": password}, headers=headers or CSRF)


def _notices(env: Env) -> list[notifier.Notification]:  # noqa: F811
    return [n for n in env.local.notifications if n.kind == "security_notice"]


def test_sign_in_from_a_new_client_sends_a_notice(env: Env) -> None:  # noqa: F811
    env.member("ada@example.com")  # first session: accepting the invitation, no notice
    assert env.login("ada@example.com").status_code == 200  # same client as before
    assert _notices(env) == []

    response = login_from(env, "ada@example.com", headers=OTHER_BROWSER)
    assert response.status_code == 200
    (notice,) = _notices(env)
    assert notice.email == "ada@example.com" and notice.link == ""
    assert "Firefox/140.0" in (notice.message or "") and "new sign-in" in (notice.message or "")

    # That client is known now.
    login_from(env, "ada@example.com", headers=OTHER_BROWSER)
    assert len(_notices(env)) == 1


def test_failed_sign_in_sends_no_notice(env: Env) -> None:  # noqa: F811
    env.member("ada@example.com")
    response = login_from(env, "ada@example.com", "wrong password", OTHER_BROWSER)
    assert response.status_code == 401
    assert _notices(env) == []


@pytest.mark.parametrize(("mode", "expected"), [("always", 2), ("off", 0)])
def test_sign_in_notice_modes(env: Env, monkeypatch: pytest.MonkeyPatch, mode: str, expected: int) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNIN_NOTICE", mode)
    env.member("ada@example.com")
    env.login("ada@example.com")
    login_from(env, "ada@example.com", headers=OTHER_BROWSER)
    assert len(_notices(env)) == expected


def test_notice_delivery_failure_never_blocks_sign_in(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "LOCAL_AUTH_SIGNIN_NOTICE", "always")
    env.member("ada@example.com")
    # An unreachable relay: SMTPNotifier logs the failure and never raises.
    unreachable = notifier.SMTPNotifier(host="127.0.0.1", port=1, sender="bi@example.com", tls="none", timeout=1)
    notifier.set_notifier(unreachable)
    response = env.login("ada@example.com")
    assert response.status_code == 200 and response.json()["access_token"]


# --------------------------------------------------------------------------- email retry queue


class FlakyRelay(notifier.SMTPNotifier):
    """An SMTP notifier whose relay fails `failures` times, then accepts every message."""

    def __init__(self, failures: int) -> None:
        super().__init__(host="relay.invalid", sender="bi@example.com", tls="none")
        self.failures = failures
        self.delivered: list[EmailMessage] = []

    def deliver(self, message: EmailMessage) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise smtplib.SMTPServerDisconnected("relay down")
        self.delivered.append(message)


def _request_reset(env: Env) -> None:  # noqa: F811
    response = env.client.post("/api/v1/auth/password/reset-request", json={"email": "ada@example.com"}, headers=CSRF)
    assert response.status_code == 202


def _outbox(env: Env) -> list[dict]:  # noqa: F811
    with env.owner() as conn:
        return conn.execute("SELECT * FROM local_email_outbox ORDER BY created_at").fetchall()


def _make_due(env: Env) -> None:  # noqa: F811
    with env.owner() as conn:
        conn.execute("UPDATE local_email_outbox SET next_attempt_at = now() - interval '1 second'")


def test_failed_email_is_queued_encrypted_and_retried(env: Env, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    env.member("ada@example.com")
    relay = FlakyRelay(failures=2)
    notifier.set_notifier(relay)
    _request_reset(env)
    (row,) = _outbox(env)
    assert row["kind"] == "password_reset" and row["attempts"] == 1
    assert row["last_error"] == "SMTPServerDisconnected"
    # Neither the recipient nor any token in clear; it expires with the reset link at the latest.
    assert "ada@example.com" not in row["payload"] and "token" not in row["payload"]
    assert (row["expires_at"] - row["created_at"]).total_seconds() <= settings.LOCAL_AUTH_RESET_TOKEN_TTL_SECONDS + 5
    assert row["next_attempt_at"] > row["created_at"]

    # Not due yet: nothing happens.
    assert auth_housekeeping.retry_emails(env.db.app_url).sent == 0
    _make_due(env)
    second = auth_housekeeping.retry_emails(env.db.app_url)
    assert second.rescheduled == 1
    (row,) = _outbox(env)
    assert row["attempts"] == 2

    _make_due(env)
    assert auth_maintenance.main(["--database-url", env.db.app_url, "retry-emails"]) == 0
    assert "Sent 1" in capsys.readouterr().out
    assert _outbox(env) == []
    (message,) = relay.delivered
    assert message["To"] == "ada@example.com" and "#token=" in message.get_body(("plain",)).get_content()


def test_retries_are_bounded(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "EMAIL_RETRY_MAX_ATTEMPTS", 2)
    env.member("ada@example.com")
    notifier.set_notifier(FlakyRelay(failures=10))
    _request_reset(env)
    for _ in range(2):
        _make_due(env)
        auth_housekeeping.retry_emails(env.db.app_url)
    assert _outbox(env) == []  # first failure + 2 retries, then given up


def test_queue_can_be_disabled(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "EMAIL_RETRY_MAX_ATTEMPTS", 0)
    env.member("ada@example.com")
    notifier.set_notifier(FlakyRelay(failures=1))
    _request_reset(env)
    assert _outbox(env) == []


def test_expired_emails_are_not_retried_and_purged(env: Env) -> None:  # noqa: F811
    env.member("ada@example.com")
    relay = FlakyRelay(failures=1)
    notifier.set_notifier(relay)
    _request_reset(env)
    with env.owner() as conn:
        conn.execute(
            "UPDATE local_email_outbox SET expires_at = now() - interval '1 second', "
            "next_attempt_at = now() - interval '1 second'"
        )
    assert auth_housekeeping.retry_emails(env.db.app_url).sent == 0 and relay.delivered == []
    counts = auth_housekeeping.purge(env.db.app_url)
    assert counts is not None and counts.emails == 1
    assert _outbox(env) == []


def test_runtime_role_cannot_read_the_outbox(env: Env) -> None:  # noqa: F811
    with get_connection(env.db.app_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM local_email_outbox")
