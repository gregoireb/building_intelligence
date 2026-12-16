"""Provision the split database roles (`bi_owner`, `bi_app`) on an existing database.

Runs `backend/db/roles.sql` as a superuser. Role names and passwords are taken from the
configured connection strings, so the roles created are exactly the ones the backend uses:

- owner role: user/password of `DATABASE_MIGRATION_URL`
- app role:   user/password of `DATABASE_URL`

CLI (from the repository root, or `backend/` with `PYTHONPATH=..`):

    python -m backend.db.roles --admin-url postgresql://building:building@localhost:5442/building_intelligence

The admin URL must point to the application database (grants and ownership are per database).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from backend.core.config import settings

ROLES_SQL_PATH = Path(__file__).resolve().parent / "roles.sql"


@dataclass(frozen=True)
class RoleCredentials:
    """Login role name and password."""

    name: str
    password: str


def credentials_from_url(url: str, label: str) -> RoleCredentials:
    """Extract the role name and password from a libpq connection string."""
    params = conninfo_to_dict(url)
    name, password = params.get("user") or "", params.get("password") or ""
    if not name or not password:
        msg = f"{label} must include a user name and a password."
        raise ValueError(msg)
    return RoleCredentials(str(name), str(password))


def provision_roles(admin_conn: psycopg.Connection, owner: RoleCredentials, app: RoleCredentials) -> None:
    """Create/update both roles and their grants in the database `admin_conn` is connected to.

    `admin_conn` must be a superuser connection in autocommit mode.
    """
    for key, value in (
        ("bi.owner_role", owner.name),
        ("bi.owner_password", owner.password),
        ("bi.app_role", app.name),
        ("bi.app_password", app.password),
    ):
        admin_conn.execute("SELECT set_config(%s, %s, false)", (key, value))
    try:
        admin_conn.execute(ROLES_SQL_PATH.read_text(encoding="utf-8"))
    finally:
        # Do not leave passwords in the session settings.
        for key in ("bi.owner_password", "bi.app_password"):
            admin_conn.execute("SELECT set_config(%s, '', false)", (key,))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.db.roles", description=__doc__.split("\n")[0])
    parser.add_argument(
        "--admin-url",
        required=True,
        help="Superuser connection string to the application database.",
    )
    args = parser.parse_args(argv)
    try:
        if not settings.DATABASE_MIGRATION_URL:
            msg = "DATABASE_MIGRATION_URL is not set (owner role)."
            raise ValueError(msg)
        owner = credentials_from_url(settings.DATABASE_MIGRATION_URL, "DATABASE_MIGRATION_URL")
        app = credentials_from_url(settings.DATABASE_URL, "DATABASE_URL")
        admin_user = conninfo_to_dict(args.admin_url).get("user")
        if admin_user in {owner.name, app.name}:
            msg = f"The admin URL user '{admin_user}' must differ from the owner and app roles."
            raise ValueError(msg)
        with psycopg.connect(args.admin_url, autocommit=True) as conn:
            provision_roles(conn, owner, app)
            database = conn.info.dbname
    except (ValueError, psycopg.Error) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    print(f"Roles '{owner.name}' (owner) and '{app.name}' (app) are provisioned on database '{database}'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
