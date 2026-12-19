"""Delivery of one-time links (invitations, password resets) and security notices to
local-account users.

LOCAL_AUTH_NOTIFIER selects the notifier:

- `smtp`: `SMTPNotifier` emails a plain-text + HTML message (`backend.core.email_templates`)
  through the SMTP_* relay (stdlib smtplib, STARTTLS or implicit TLS, certificate verified).
- `console` (default, development): `ConsoleNotifier` writes the link to the server's stderr
  for the developer to pass on. Refused in staging/prod by the startup guard; even there it
  would withhold the link.
- `none`: `NullNotifier` drops everything (explicitly disabled).

Tests or other integrations install their own with `set_notifier(...)`.

Callers send from a background task (`BackgroundTasks.add_task(get_notifier().send, ...)`), after
the response: delivery never blocks or fails a request. `SMTPNotifier.send` never raises; it
logs failures without the link or token and queues the email for retry
(`backend.core.email_queue`, EMAIL_RETRY_*). A notifier with a `deliver_notification` method
(raising on failure) is what the retry housekeeping uses.

Links carry the token in the URL fragment (`#token=...`): browsers never send fragments to
servers, so the token stays out of access logs and `Referer` headers. Never log these links.
Console output bypasses the logging pipeline on purpose: log redaction would mask the token,
and log shippers should not collect it.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import sys
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Protocol
from urllib.parse import quote

from backend.core.config import settings
from backend.core.email_templates import render

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Notification:
    # "invitation" | "password_reset" | "set_password" | "mfa_reset" | "security_notice"
    kind: str
    email: str
    link: str = ""
    expires_at: datetime | None = None
    tenant: str | None = None
    # Free text for notices (mfa_reset, security_notice); never a secret.
    message: str | None = None


class Notifier(Protocol):
    def send(self, notification: Notification) -> None: ...


class ConsoleNotifier:
    """Write the link to stderr (development, or manual delivery by an operator)."""

    def send(self, notification: Notification) -> None:
        expires = (
            f" (expires {notification.expires_at:%Y-%m-%d %H:%M} UTC)"
            if notification.expires_at
            else ""
        )
        tenant = f" for tenant '{notification.tenant}'" if notification.tenant else ""
        link = notification.link
        if link and settings.is_strict_environment:  # defence in depth: refused at startup
            link = "<link withheld outside dev/test: configure LOCAL_AUTH_NOTIFIER=smtp>"
        detail = link or notification.message or ""
        print(
            f"[local-auth] {notification.kind}{tenant} -> {notification.email}{expires}: {detail}",
            file=sys.stderr,
            flush=True,
        )


class NullNotifier:
    def send(self, notification: Notification) -> None:
        return None


def build_message(notification: Notification, *, sender: str) -> EmailMessage:
    """The email of a notification: plain text with an HTML alternative."""
    rendered = render(notification)
    message = EmailMessage()
    message["Subject"] = rendered.subject
    message["From"] = sender
    message["To"] = notification.email
    message["Date"] = formatdate(localtime=False)
    domain = sender.rpartition("@")[2].strip("> ") or None
    message["Message-ID"] = make_msgid(domain=domain)
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(rendered.text)
    message.add_alternative(rendered.html, subtype="html")
    return message


class SMTPNotifier:
    """Email through an SMTP relay (SMTP_* settings). Never raises: failures are logged."""

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        sender: str | None = None,
        tls: str | None = None,
        timeout: int | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.host = host if host is not None else settings.SMTP_HOST
        self.port = port if port is not None else settings.SMTP_PORT
        self.username = username if username is not None else settings.SMTP_USERNAME
        self.password = password if password is not None else settings.SMTP_PASSWORD
        self.sender = sender if sender is not None else settings.SMTP_FROM
        self.tls = tls if tls is not None else settings.SMTP_TLS
        self.timeout = timeout if timeout is not None else settings.SMTP_TIMEOUT_SECONDS
        self._ssl_context = ssl_context

    def _context(self) -> ssl.SSLContext:
        return self._ssl_context or ssl.create_default_context()

    def _connect(self) -> smtplib.SMTP:
        if self.tls == "ssl":
            return smtplib.SMTP_SSL(
                self.host, self.port, timeout=self.timeout, context=self._context()
            )
        return smtplib.SMTP(self.host, self.port, timeout=self.timeout)

    def deliver(self, message: EmailMessage) -> None:
        """Send one message; raises smtplib / OSError exceptions."""
        with self._connect() as smtp:
            smtp.ehlo()
            if self.tls == "starttls":
                smtp.starttls(context=self._context())
                smtp.ehlo()
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(message)

    def deliver_notification(self, notification: Notification) -> None:
        """Send one notification; raises on failure (used by the retry queue)."""
        self.deliver(build_message(notification, sender=self.sender))

    def send(self, notification: Notification) -> None:
        try:
            self.deliver_notification(notification)
        except Exception as exc:  # noqa: BLE001 - runs after the response; log, never leak
            # Neither the message nor the exception text: they could quote the link.
            logger.error(
                "Email notification '%s' could not be sent (%s%s).",
                notification.kind,
                type(exc).__name__,
                f", SMTP {exc.smtp_code}" if isinstance(exc, smtplib.SMTPResponseException) else "",
            )
            from backend.core.email_queue import enqueue_failed  # noqa: PLC0415 - avoid an import cycle

            enqueue_failed(notification, exc)
            return
        logger.info("Email notification '%s' sent.", notification.kind)


_custom: Notifier | None = None


def set_notifier(notifier: Notifier | None) -> None:
    """Install a notifier (tests, other integrations); None restores the LOCAL_AUTH_NOTIFIER one."""
    global _custom
    _custom = notifier


def get_notifier() -> Notifier:
    if _custom is not None:
        return _custom
    if settings.LOCAL_AUTH_NOTIFIER == "smtp":
        return SMTPNotifier()
    return ConsoleNotifier() if settings.LOCAL_AUTH_NOTIFIER == "console" else NullNotifier()


LINK_PATHS = {
    "invitation": "/auth/accept-invitation",
    "password_reset": "/auth/reset-password",
    "set_password": "/auth/accept-invitation",
}


def link_for(kind: str, token: str) -> str:
    """SPA link carrying `token` in the fragment."""
    return f"{settings.LOCAL_AUTH_LINK_BASE_URL.rstrip('/')}{LINK_PATHS[kind]}#token={quote(token, safe='')}"
