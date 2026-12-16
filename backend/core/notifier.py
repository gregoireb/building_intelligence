"""Delivery of one-time links (invitations, password resets) to local-account users.

There is no email infrastructure yet: `ConsoleNotifier` (LOCAL_AUTH_NOTIFIER=console, the
default) writes the link to the server's stderr for the operator or developer to pass on, and
`NullNotifier` (`none`) drops it. An email (or chat) integration implements `Notifier` and is
installed at startup with `set_notifier(...)`.

Links carry the token in the URL fragment (`#token=...`): browsers never send fragments to
servers, so the token stays out of access logs and `Referer` headers.

Console output bypasses the logging pipeline on purpose: log redaction would mask the token, and
log shippers should not collect it. Never log these links elsewhere.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import quote

from backend.core.config import settings


@dataclass(frozen=True)
class Notification:
    kind: str  # "invitation" | "password_reset" | "set_password"
    email: str
    link: str
    expires_at: datetime | None = None
    tenant: str | None = None


class Notifier(Protocol):
    def send(self, notification: Notification) -> None: ...


class ConsoleNotifier:
    """Write the link to stderr (development, or manual delivery by an operator)."""

    def send(self, notification: Notification) -> None:
        expires = f" (expires {notification.expires_at:%Y-%m-%d %H:%M} UTC)" if notification.expires_at else ""
        tenant = f" for tenant '{notification.tenant}'" if notification.tenant else ""
        print(
            f"[local-auth] {notification.kind}{tenant} -> {notification.email}{expires}: {notification.link}",
            file=sys.stderr,
            flush=True,
        )


class NullNotifier:
    def send(self, notification: Notification) -> None:
        return None


_custom: Notifier | None = None


def set_notifier(notifier: Notifier | None) -> None:
    """Install a notifier (email integration, tests); None restores the LOCAL_AUTH_NOTIFIER one."""
    global _custom
    _custom = notifier


def get_notifier() -> Notifier:
    if _custom is not None:
        return _custom
    return ConsoleNotifier() if settings.LOCAL_AUTH_NOTIFIER == "console" else NullNotifier()


LINK_PATHS = {
    "invitation": "/auth/accept-invitation",
    "password_reset": "/auth/reset-password",
    "set_password": "/auth/accept-invitation",
}


def link_for(kind: str, token: str) -> str:
    """SPA link carrying `token` in the fragment."""
    return f"{settings.LOCAL_AUTH_LINK_BASE_URL.rstrip('/')}{LINK_PATHS[kind]}#token={quote(token, safe='')}"
