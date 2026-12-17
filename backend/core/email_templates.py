"""Plain-text and HTML bodies of the account emails (invitations, resets, security notices).

`render(notification)` returns the subject, a plain-text body and a minimal HTML alternative.
Every interpolated value is HTML-escaped in the HTML part. Links already carry their token in
the URL fragment (`backend.core.notifier.link_for`).
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

from backend.core.config import settings

if TYPE_CHECKING:  # pragma: no cover
    from backend.core.notifier import Notification


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


IGNORE_HINT = (
    "If you did not expect this email, you can ignore it; nothing changes without the link."
)
SECURITY_HINT = "If this was not you, reset your password and contact your administrator."


def _expiry(notification: Notification) -> str:
    if notification.expires_at is None:
        return ""
    return f"The link expires on {notification.expires_at:%Y-%m-%d %H:%M} UTC and works once."


def _content(notification: Notification) -> tuple[str, list[str], str | None, str, str]:
    """(subject, paragraphs, link, link label, closing hint) of a notification kind."""
    app = settings.APP_NAME
    tenant = notification.tenant or "a workspace"
    if notification.kind in {"invitation", "set_password"}:
        return (
            f"You are invited to {tenant} on {app}",
            [
                f"You have been invited to join {tenant} on {app}.",
                "Open the link below to set your password (or confirm your existing one) and sign in.",
                _expiry(notification),
            ],
            notification.link or None,
            "Accept the invitation",
            IGNORE_HINT,
        )
    if notification.kind == "password_reset":
        return (
            f"Reset your {app} password",
            [
                f"Someone asked to reset the password of your {app} account.",
                "Open the link below to choose a new password. Every signed-in session will be ended.",
                _expiry(notification),
            ],
            notification.link or None,
            "Choose a new password",
            "If you did not ask for this, ignore this email: your password stays unchanged.",
        )
    if notification.kind == "mfa_reset":
        return (
            f"Two-factor authentication was reset on your {app} account",
            [
                notification.message
                or "The two-factor authentication of your account was reset by an administrator.",
                "You will be asked to set it up again at your next sign-in."
                if not notification.link
                else _expiry(notification),
            ],
            notification.link or None,
            "Set up two-factor authentication",
            SECURITY_HINT,
        )
    return (
        f"Security notice for your {app} account",
        [notification.message or "A security-relevant change was made to your account."],
        notification.link or None,
        "Review your account",
        SECURITY_HINT,
    )


def render(notification: Notification) -> RenderedEmail:
    subject, paragraphs, link, label, hint = _content(notification)
    paragraphs = [p for p in paragraphs if p]
    text_parts = ["Hello,", *paragraphs]
    if link:
        text_parts.append(f"{label}: {link}")
    text_parts += [hint, f"-- {settings.APP_NAME}"]
    text = "\n\n".join(text_parts) + "\n"

    html_parts = ["<p>Hello,</p>", *(f"<p>{escape(p)}</p>" for p in paragraphs)]
    if link:
        html_parts.append(
            f'<p><a href="{escape(link, quote=True)}">{escape(label)}</a></p>'
            f'<p style="color:#555;font-size:12px">Or copy this address into your browser: {escape(link)}</p>'
        )
    html_parts += [
        f'<p style="color:#555;font-size:12px">{escape(hint)}</p>',
        f"<p>{escape(settings.APP_NAME)}</p>",
    ]
    html = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{escape(subject)}</title></head>"
        '<body style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1f2937">'
        + "".join(html_parts)
        + "</body></html>"
    )
    return RenderedEmail(subject=subject, text=text, html=html)
