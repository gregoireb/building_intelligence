"""Housekeeping of local-account credentials (ticket #211).

`purge()` deletes what has been dead for longer than AUTH_PURGE_RETENTION_DAYS:

- sessions (refresh token families) that were revoked, passed their absolute lifetime or whose
  every refresh token expired, with their tokens;
- rotated refresh tokens of live sessions, once expired;
- used or expired password-reset tokens;
- accepted, revoked or expired tenant invitations (every tenant, under row-level security);
- expired emails of the retry queue (no retention: their links are dead).

`retry_emails()` retries the due emails of the queue (`backend.core.email_queue`) under its own
advisory lock. The periodic loop runs it every EMAIL_RETRY_INTERVAL_SECONDS and the purge every
AUTH_PURGE_INTERVAL_SECONDS.

It runs from the CLI (`python -m backend.auth_maintenance purge`, e.g. a cron job) and, when
AUTH_PURGE_INTERVAL_SECONDS > 0, periodically inside the API (`run_periodic_purge`). A session
advisory lock makes concurrent runs (several API replicas, a CLI run) skip instead of racing.
The runtime role is enough: the credential tables are reached through `local_auth_purge`.
"""

from __future__ import annotations

import asyncio
import logging
import random
from uuid import UUID

from backend.core import email_queue
from backend.core.config import settings
from backend.core.request_context import current_client
from backend.db import auth_sessions, email_outbox
from backend.db.auth_sessions import PurgeCounts
from backend.db.database import Connection, get_connection
from backend.db.tenancy import TenantContext, tenant_tx

logger = logging.getLogger(__name__)

# Arbitrary constant identifying the purge lock ("BI_PURGE" in ASCII).
PURGE_LOCK_KEY = 0x42495F5055524745
# "BI_EMAIL" in ASCII: one email retry run at a time across replicas and CLI runs.
EMAIL_RETRY_LOCK_KEY = 0x42495F454D41494C
DAY_SECONDS = 86_400


def record_session_client(conn: Connection, session_id: UUID) -> None:
    """Store the current request's client (truncated IP, User-Agent) on a session; never raises."""
    client = current_client()
    if client.ip_prefix is None and client.user_agent is None:
        return
    try:
        auth_sessions.set_session_client(
            conn, session_id, user_agent=client.user_agent, ip_prefix=client.ip_prefix
        )
    except Exception:  # noqa: BLE001 - metadata must never break a sign-in
        logger.exception("Could not record the client of a session.")


def sign_in_notice_due(conn: Connection, user_id: UUID, session_id: UUID) -> bool:
    """Whether a "new sign-in" email goes out for this new session (LOCAL_AUTH_SIGNIN_NOTICE).

    `new_client`: only when the user had other sessions and none came from the current client
    (same User-Agent and IP prefix). Never raises: on a database error no notice is sent.
    """
    mode = settings.LOCAL_AUTH_SIGNIN_NOTICE
    if mode == "off":
        return False
    if mode == "always":
        return True
    client = current_client()
    try:
        seen = auth_sessions.session_client_seen(
            conn, user_id, session_id, user_agent=client.user_agent, ip_prefix=client.ip_prefix
        )
    except Exception:  # noqa: BLE001 - a notice must never break a sign-in
        logger.exception("Could not compare the client of a new session.")
        return False
    return seen == "new"


def _purge_locked(conn: Connection, retention_seconds: int) -> PurgeCounts:
    counts = auth_sessions.purge_credentials(conn, retention_seconds)
    invitations = 0
    for tenant in conn.execute("SELECT id, slug FROM tenants ORDER BY slug").fetchall():
        with tenant_tx(conn, TenantContext(tenant_id=tenant["id"], slug=str(tenant["slug"]))):
            invitations += auth_sessions.purge_invitations(conn, retention_seconds)
    return PurgeCounts(
        sessions=counts.sessions,
        refresh_tokens=counts.refresh_tokens,
        reset_tokens=counts.reset_tokens,
        invitations=invitations,
        emails=email_outbox.purge(conn),
    )


def purge(
    database_url: str | None = None, *, retention_days: int | None = None
) -> PurgeCounts | None:
    """Run one purge; None when another process holds the purge lock (it is doing the work)."""
    days = settings.AUTH_PURGE_RETENTION_DAYS if retention_days is None else retention_days
    with get_connection(database_url) as conn:
        locked = conn.execute(
            "SELECT pg_try_advisory_lock(%s) AS ok", (PURGE_LOCK_KEY,)
        ).fetchone()["ok"]
        if not locked:
            logger.info("Auth purge skipped: another process is running it.")
            return None
        try:
            counts = _purge_locked(conn, max(0, days) * DAY_SECONDS)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (PURGE_LOCK_KEY,))
    logger.info(
        "Auth purge: %d session(s), %d refresh token(s), %d reset token(s), %d invitation(s), "
        "%d expired email(s) deleted.",
        counts.sessions,
        counts.refresh_tokens,
        counts.reset_tokens,
        counts.invitations,
        counts.emails,
    )
    return counts


def retry_emails(database_url: str | None = None) -> email_queue.RetryCounts | None:
    """Retry the due emails of the queue; None when another process holds the lock.

    Uses the configured notifier's `deliver_notification` (SMTP); with a notifier that has none
    (console, none) nothing is retried and queued emails simply expire.
    """
    from backend.core.notifier import get_notifier  # noqa: PLC0415 - import cycle

    deliver = getattr(get_notifier(), "deliver_notification", None)
    if deliver is None or not email_queue.retry_enabled():
        return email_queue.RetryCounts()
    with get_connection(database_url) as conn:
        locked = conn.execute(
            "SELECT pg_try_advisory_lock(%s) AS ok", (EMAIL_RETRY_LOCK_KEY,)
        ).fetchone()["ok"]
        if not locked:
            return None
        try:
            counts = email_queue.retry_due(conn, deliver)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (EMAIL_RETRY_LOCK_KEY,))
    if counts.sent or counts.rescheduled or counts.dropped:
        logger.info(
            "Email retry: %d sent, %d rescheduled, %d given up.",
            counts.sent,
            counts.rescheduled,
            counts.dropped,
        )
    return counts


async def run_periodic_purge(interval_seconds: int) -> None:
    """Purge every `interval_seconds` and retry queued emails every EMAIL_RETRY_INTERVAL_SECONDS
    (first run after a random delay that spreads replicas)."""
    tick = min(interval_seconds, settings.EMAIL_RETRY_INTERVAL_SECONDS)
    await asyncio.sleep(random.uniform(1, min(interval_seconds, 300)))  # noqa: S311 - not security
    elapsed = interval_seconds  # purge at the first run
    while True:
        if elapsed >= interval_seconds:
            elapsed = 0
            try:
                await asyncio.to_thread(purge)
            except Exception:  # noqa: BLE001 - keep the loop alive; the next run retries
                logger.exception("Auth purge failed.")
        try:
            await asyncio.to_thread(retry_emails)
        except Exception:  # noqa: BLE001 - keep the loop alive
            logger.exception("Email retry failed.")
        await asyncio.sleep(tick)
        elapsed += tick
