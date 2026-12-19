"""Local-account housekeeping CLI (ticket #211).

From the repository root (or `backend/` with `PYTHONPATH=..`):

    python -m backend.auth_maintenance purge                     # AUTH_PURGE_RETENTION_DAYS
    python -m backend.auth_maintenance purge --retention-days 0  # everything already dead
    python -m backend.auth_maintenance retry-emails              # retry the queued emails now

Deletes revoked or expired sessions and refresh tokens, used or expired password-reset tokens
and accepted, revoked or expired invitations older than the retention, and expired emails of
the retry queue. `retry-emails` retries the due emails of the queue (EMAIL_RETRY_*). Safe to schedule (cron,
Kubernetes CronJob) next to API replicas running the periodic purge: an advisory lock lets one
run at a time. The runtime role (DATABASE_URL) is enough.
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from backend.core import auth_housekeeping


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.auth_maintenance", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--database-url", help="Connection string (default: DATABASE_URL).")
    sub = parser.add_subparsers(dest="command", required=True)
    purge = sub.add_parser(
        "purge", help="Delete expired/revoked sessions, used tokens and old invitations."
    )
    purge.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="Keep dead records this many days (default: AUTH_PURGE_RETENTION_DAYS).",
    )
    sub.add_parser("retry-emails", help="Retry the due emails of the retry queue.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "retry-emails":
        return _retry_emails(args.database_url)
    if args.retention_days is not None and args.retention_days < 0:
        print("ERROR --retention-days must be >= 0.", file=sys.stderr)
        return 1
    try:
        counts = auth_housekeeping.purge(args.database_url, retention_days=args.retention_days)
    except psycopg.Error as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    if counts is None:
        print("Skipped: another purge is running.")
        return 0
    print(
        f"Deleted {counts.sessions} session(s), {counts.refresh_tokens} refresh token(s), "
        f"{counts.reset_tokens} reset token(s), {counts.invitations} invitation(s), "
        f"{counts.emails} expired email(s)."
    )
    return 0


def _retry_emails(database_url: str | None) -> int:
    try:
        counts = auth_housekeeping.retry_emails(database_url)
    except psycopg.Error as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    if counts is None:
        print("Skipped: another email retry is running.")
        return 0
    print(f"Sent {counts.sent}, rescheduled {counts.rescheduled}, gave up {counts.dropped} email(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
