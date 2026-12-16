"""Tenant onboarding CLI (ADR 0001): create tenants and map IdP tenant identifiers to them.

The runtime role (`bi_app`) can only read `tenants` and `tenant_identities`, so this runs with
the owner role (`DATABASE_MIGRATION_URL`) or `--database-url` (owner or superuser).

From the repository root (or `backend/` with `PYTHONPATH=..`):

    python -m backend.tenants list
    python -m backend.tenants create acme --name "Acme Inspections" \\
        --issuer https://sso.example.com/realms/building --external-id acme
    python -m backend.tenants add-identity acme --issuer <iss> --external-id <tenant claim value>
    python -m backend.tenants suspend acme      # every request of the tenant gets 403
    python -m backend.tenants activate acme

`--issuer` is the exact token `iss` (OIDC_ISSUER_URL); `--external-id` is the value of the tenant
claim (Entra `tid`, Keycloak organization alias, `OIDC_TENANT_CLAIM`, ...). A user reaches a
tenant only when the token's (issuer, tenant claim value) pair is mapped here.
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from backend.core.config import settings
from backend.db.database import get_connection
from backend.db.tenancy import (
    TenantNotFoundError,
    add_tenant_identity,
    create_tenant,
    list_tenants,
    set_tenant_status,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m backend.tenants", description=__doc__.split("\n")[0])
    parser.add_argument(
        "--database-url",
        help="Owner (or superuser) connection string (default: DATABASE_MIGRATION_URL, then DATABASE_URL).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List tenants and their identity mappings.")

    create = sub.add_parser("create", help="Create a tenant, optionally with one identity mapping.")
    create.add_argument("slug", help="Tenant slug: lowercase letters, digits, inner hyphens (X-Tenant value).")
    create.add_argument("--name", required=True, help="Display name.")
    create.add_argument("--issuer", help="Token issuer (exact `iss`).")
    create.add_argument("--external-id", help="Tenant claim value asserted by that issuer.")

    identity = sub.add_parser("add-identity", help="Map an (issuer, tenant claim value) pair to a tenant.")
    identity.add_argument("slug")
    identity.add_argument("--issuer", required=True)
    identity.add_argument("--external-id", required=True)

    for name, help_text in (("suspend", "Suspend a tenant (403 on every request)."), ("activate", "Re-activate a tenant.")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("slug")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    url = args.database_url or settings.migration_database_url
    try:
        if args.command == "create" and bool(args.issuer) != bool(args.external_id):
            raise ValueError("--issuer and --external-id go together.")
        with get_connection(url) as conn:
            if args.command == "list":
                for row in list_tenants(conn):
                    identities = ", ".join(row["identities"]) or "-"
                    print(f"{row['slug']:<24}{row['status']:<11}{row['id']}  {row['name']}  [{identities}]")
                return 0
            if args.command == "create":
                with conn.transaction():
                    tenant = create_tenant(conn, args.slug, args.name)
                    if args.issuer:
                        add_tenant_identity(conn, args.slug, args.issuer, args.external_id)
                print(f"Created tenant '{tenant['slug']}' ({tenant['id']}).")
                return 0
            if args.command == "add-identity":
                add_tenant_identity(conn, args.slug, args.issuer, args.external_id)
                print(f"Mapped ({args.issuer}, {args.external_id}) to tenant '{args.slug}'.")
                return 0
            status = "suspended" if args.command == "suspend" else "active"
            set_tenant_status(conn, args.slug, status)
            print(f"Tenant '{args.slug}' is {status}.")
            return 0
    except psycopg.errors.InsufficientPrivilege:
        print(
            "ERROR this role cannot write tenants: use the owner role (DATABASE_MIGRATION_URL) "
            "or --database-url.",
            file=sys.stderr,
        )
        return 1
    except psycopg.errors.UniqueViolation as exc:
        print(f"ERROR already exists: {exc.diag.message_detail or exc}", file=sys.stderr)
        return 1
    except (ValueError, TenantNotFoundError, psycopg.Error) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
