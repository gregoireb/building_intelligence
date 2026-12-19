"""Session client metadata (IP truncation, User-Agent) and the periodic purge loop (#211)."""

from __future__ import annotations

import asyncio

import pytest

from backend.core import auth_housekeeping
from backend.core.request_context import (
    USER_AGENT_MAX_LENGTH,
    clean_user_agent,
    client_info,
    ip_prefix,
)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("203.0.113.77", "203.0.113.0/24"),
        ("2001:db8:1234:5678::1", "2001:db8:1234::/48"),
        ("::ffff:198.51.100.9", "198.51.100.0/24"),
        ("testclient", None),
        ("", None),
        (None, None),
    ],
)
def test_ip_prefix_truncates(address: str | None, expected: str | None) -> None:
    assert ip_prefix(address) == expected


def test_user_agent_is_cleaned_and_truncated() -> None:
    assert clean_user_agent("  Firefox\r\n/1\x00 ") == "Firefox/1"
    assert len(clean_user_agent("x" * 1000) or "") == USER_AGENT_MAX_LENGTH
    assert clean_user_agent("\x00") is None
    assert client_info("192.0.2.1", None).ip_prefix == "192.0.2.0/24"


def test_periodic_purge_survives_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def fake_purge() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database down")

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(auth_housekeeping, "purge", fake_purge)
    monkeypatch.setattr(auth_housekeeping, "retry_emails", lambda: None)
    monkeypatch.setattr(auth_housekeeping.settings, "EMAIL_RETRY_INTERVAL_SECONDS", 3600)
    monkeypatch.setattr(auth_housekeeping.asyncio, "sleep", fake_sleep)

    async def inline(function, *args):  # noqa: ANN001, ANN202
        return function(*args)

    monkeypatch.setattr(auth_housekeeping.asyncio, "to_thread", inline)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(auth_housekeeping.run_periodic_purge(3600))
    assert (
        len(calls) == 3 and sleeps[1:] == [3600, 3600, 3600] and 1 <= sleeps[0] <= 300
    )


def test_periodic_loop_retries_emails_between_purges(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    sleeps: list[float] = []

    def fake_retry() -> None:
        events.append("retry")
        if events.count("retry") == 1:
            raise RuntimeError("database down")

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 5:
            raise asyncio.CancelledError

    async def inline(function, *args):  # noqa: ANN001, ANN202
        return function(*args)

    monkeypatch.setattr(auth_housekeeping, "purge", lambda: events.append("purge"))
    monkeypatch.setattr(auth_housekeeping, "retry_emails", fake_retry)
    monkeypatch.setattr(auth_housekeeping.settings, "EMAIL_RETRY_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(auth_housekeeping.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(auth_housekeeping.asyncio, "to_thread", inline)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(auth_housekeeping.run_periodic_purge(120))
    assert sleeps[1:] == [60] * 5
    assert events == ["purge", "retry", "retry", "purge", "retry", "retry", "purge", "retry"]
