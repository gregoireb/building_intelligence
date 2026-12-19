"""Local-account follow-ups: "new sign-in" security email."""

from __future__ import annotations

import pytest

from backend.core import notifier
from backend.core.config import settings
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
