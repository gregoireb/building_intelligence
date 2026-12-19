"""Retry queue of failed emails (invitations, resets, security notices).

When `SMTPNotifier.send` cannot deliver a notification, `enqueue_failed` stores it in
`local_email_outbox` (core/0017) and the housekeeping (`retry_due`, run by the periodic loop of
`backend.core.auth_housekeeping` or `python -m backend.auth_maintenance retry-emails`) tries
again with exponential backoff: EMAIL_RETRY_BASE_SECONDS, doubled after every failure, capped at
EMAIL_RETRY_MAX_DELAY_SECONDS, for at most EMAIL_RETRY_MAX_ATTEMPTS retries.

Secrets: the payload (recipient, link with its one-time token, message) is sealed with the MFA
encryption key (AES-256-GCM, row id as associated data) and a row never outlives its link: it
expires with the notification (`expires_at`), or after EMAIL_RETRY_MAX_AGE_SECONDS for notices
without a link, and the purge deletes expired rows without retention. Logs carry the kind and the
exception class only.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from backend.core import mfa
from backend.core.config import settings
from backend.db import email_outbox
from backend.db.database import Connection, get_connection

if TYPE_CHECKING:  # pragma: no cover
    from backend.core.notifier import Notification

logger = logging.getLogger(__name__)

AAD_PREFIX = b"email-outbox:"
BATCH_SIZE = 100


def retry_enabled() -> bool:
    return settings.EMAIL_RETRY_MAX_ATTEMPTS > 0


def backoff_seconds(failures: int) -> int:
    """Delay before the next attempt after `failures` failed attempts (1, 2, ...)."""
    delay = settings.EMAIL_RETRY_BASE_SECONDS * (2 ** max(0, failures - 1))
    return int(min(delay, settings.EMAIL_RETRY_MAX_DELAY_SECONDS))


def error_label(exc: BaseException) -> str:
    """Exception class (and SMTP code): never the message, which could quote the link."""
    code = getattr(exc, "smtp_code", None)
    return f"{type(exc).__name__}{f' SMTP {code}' if isinstance(code, int) else ''}"[:200]


def _expiry(notification: Notification, now: datetime) -> datetime:
    limit = now + timedelta(seconds=settings.EMAIL_RETRY_MAX_AGE_SECONDS)
    if notification.expires_at is None:
        return limit
    expires = notification.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return min(expires, limit)


def _serialize(notification: Notification) -> bytes:
    data: dict[str, Any] = asdict(notification)
    data["expires_at"] = notification.expires_at.isoformat() if notification.expires_at else None
    return json.dumps(data).encode("utf-8")


def _deserialize(raw: bytes) -> Notification:
    from backend.core.notifier import Notification

    data = json.loads(raw.decode("utf-8"))
    if data.get("expires_at"):
        data["expires_at"] = datetime.fromisoformat(data["expires_at"])
    return Notification(**data)


def enqueue_failed(
    notification: Notification, exc: BaseException, *, database_url: str | None = None
) -> bool:
    """Queue a notification whose first delivery failed. Never raises; False when not queued."""
    if not retry_enabled():
        return False
    now = datetime.now(timezone.utc)
    expires_at = _expiry(notification, now)
    if expires_at <= now:
        return False
    email_id = uuid.uuid4()
    try:
        payload = mfa.seal(_serialize(notification), AAD_PREFIX + email_id.bytes)
        with get_connection(database_url) as conn:
            email_outbox.enqueue(
                conn,
                email_id,
                kind=notification.kind,
                payload=payload,
                retry_in_seconds=backoff_seconds(1),
                expires_at=expires_at,
                error=error_label(exc),
            )
    except Exception as queue_exc:  # noqa: BLE001 - runs after the response; log, never leak
        logger.error(
            "Email notification '%s' could not be queued for retry (%s).",
            notification.kind,
            type(queue_exc).__name__,
        )
        return False
    logger.info("Email notification '%s' queued for retry.", notification.kind)
    return True


@dataclass(frozen=True)
class RetryCounts:
    sent: int = 0
    rescheduled: int = 0
    dropped: int = 0


def retry_due(conn: Connection, deliver: Any) -> RetryCounts:
    """Retry the due emails with `deliver(notification)` (raises on failure)."""
    sent = rescheduled = dropped = 0
    for row in email_outbox.due(conn, BATCH_SIZE):
        email_id, kind, failures = row["id"], row["kind"], int(row["attempts"])
        try:
            raw, _ = mfa.unseal(row["payload"], AAD_PREFIX + email_id.bytes)
            notification = _deserialize(raw)
        except (mfa.SecretDecryptionError, ValueError, TypeError):
            # e.g. the ephemeral development key changed at restart: nothing to retry with.
            logger.warning("Queued email '%s' cannot be decrypted: dropped.", kind)
            email_outbox.done(conn, email_id)
            dropped += 1
            continue
        try:
            deliver(notification)
        except Exception as exc:  # noqa: BLE001 - retried later or given up
            if failures >= settings.EMAIL_RETRY_MAX_ATTEMPTS:
                logger.error(
                    "Email notification '%s' given up after %d retries (%s).", kind, failures, error_label(exc)
                )
                email_outbox.done(conn, email_id)
                dropped += 1
            else:
                email_outbox.retry_later(
                    conn, email_id, retry_in_seconds=backoff_seconds(failures + 1), error=error_label(exc)
                )
                rescheduled += 1
            continue
        email_outbox.done(conn, email_id)
        logger.info("Email notification '%s' sent on retry.", kind)
        sent += 1
    return RetryCounts(sent=sent, rescheduled=rescheduled, dropped=dropped)
