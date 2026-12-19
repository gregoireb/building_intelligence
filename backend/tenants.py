"""Tenant onboarding CLI (ADR 0001): create tenants and map IdP tenant identifiers to them.

The runtime role (`bi_app`) cannot write the registry, nor list it (row-level security and
`tenant_lookup_*` functions, migration core/0015), so this runs with the owner role
(`DATABASE_MIGRATION_URL`) or `--database-url` (owner or superuser).

From the repository root (or `backend/` with `PYTHONPATH=..`):

    python -m backend.tenants list
    python -m backend.tenants create acme --name "Acme Inspections" \\
        --issuer https://sso.example.com/realms/building --external-id acme
    python -m backend.tenants add-identity acme --issuer <iss> --external-id <tenant claim value>
    python -m backend.tenants rename acme --name "Acme Inspections SA"   # display name only
    python -m backend.tenants suspend acme      # every request of the tenant gets 403
    python -m backend.tenants activate acme

Role-based access control (ADR 0002): bootstrap the first tenant admin, map IdP groups/roles.

    python -m backend.tenants add-member acme --sub <token sub> --role tenant_admin
    python -m backend.tenants add-member acme --email ada@example.com --role tenant_admin
    python -m backend.tenants map-role acme --idp-value bi-admins --role tenant_admin
    python -m backend.tenants members acme

`add-member --sub` creates the user if they never signed in (issuer: `--issuer`, default
OIDC_ISSUER_URL); `--email` needs a user who signed in once. A role set here is kept until a
tenant admin changes it, unless a `map-role` mapping matches the user's token (the IdP wins).

Local password accounts (LOCAL_AUTH_ENABLED): bootstrap a user without an identity provider.

    python -m backend.tenants add-local-user acme --email ada@example.com --role tenant_admin

It creates an invitation and prints a one-time link (and its token): opening it in the SPA, or
`POST /api/v1/auth/invitations/accept {"token": ..., "password": ...}`, sets the password and
signs the user in. If the email already has a local account, the link adds it to the tenant
(its current password is required). The link expires after LOCAL_AUTH_INVITATION_TTL_SECONDS.

Modules (ADR 0003): list a tenant's modules, enable or disable a non-core one (audited).

    python -m backend.tenants modules acme
    python -m backend.tenants disable-module acme cadastre
    python -m backend.tenants enable-module acme cadastre

MFA of local accounts (operator actions, audited in the user's tenants):

    python -m backend.tenants reset-local-mfa --email ada@example.com   # lost device, any tenant
    python -m backend.tenants mfa-policy acme --required                 # or --not-required

`--issuer` is the exact token `iss` (OIDC_ISSUER_URL); `--external-id` is the value of the tenant
claim (Entra `tid`, Keycloak organization alias, `OIDC_TENANT_CLAIM`, ...). A user reaches a
tenant only when the token's (issuer, tenant claim value) pair is mapped here.
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from backend.core.config import settings
from backend.core.rbac import TenantRole
from backend.db.audit import record_event
from backend.db.database import Connection, get_connection
from backend.db.memberships import list_tenant_members, upsert_role_mapping, upsert_tenant_membership
from backend.db.tenancy import (
    TenantNotFoundError,
    add_tenant_identity,
    create_tenant,
    find_users_by_email,
    list_tenants,
    provision_user,
    set_tenant_name,
    set_tenant_status,
    tenant_context_for_slug,
    tenant_tx,
)

_TENANT_ROLES = [role.value for role in TenantRole]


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
    create.add_argument("--name", help="Display name (default: the slug).")
    create.add_argument("--issuer", help="Token issuer (exact `iss`).")
    create.add_argument("--external-id", help="Tenant claim value asserted by that issuer.")

    identity = sub.add_parser("add-identity", help="Map an (issuer, tenant claim value) pair to a tenant.")
    identity.add_argument("slug")
    identity.add_argument("--issuer", required=True)
    identity.add_argument("--external-id", required=True)

    rename = sub.add_parser("rename", help="Set a tenant's display name (the slug never changes).")
    rename.add_argument("slug")
    rename.add_argument("--name", required=True, help="New display name.")

    for name, help_text in (("suspend", "Suspend a tenant (403 on every request)."), ("activate", "Re-activate a tenant.")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("slug")

    member = sub.add_parser("add-member", help="Grant a tenant role to a user (bootstrap the first tenant admin).")
    member.add_argument("slug")
    who = member.add_mutually_exclusive_group(required=True)
    who.add_argument("--sub", help="Token `sub` of the user (created if they never signed in).")
    who.add_argument("--email", help="Email of a user who signed in at least once.")
    member.add_argument("--issuer", help="Token issuer for --sub (default: OIDC_ISSUER_URL).")
    member.add_argument("--role", required=True, choices=_TENANT_ROLES)
    member.add_argument("--can-create-projects", action="store_true", help="Let a member create projects.")

    mapping = sub.add_parser("map-role", help="Map an IdP group/role claim value to a tenant role.")
    mapping.add_argument("slug")
    mapping.add_argument("--idp-value", required=True, help="An entry of the token's groups or roles claim.")
    mapping.add_argument("--role", required=True, choices=_TENANT_ROLES)
    mapping.add_argument("--can-create-projects", action="store_true")

    local = sub.add_parser(
        "add-local-user", help="Invite a local (password) account into a tenant; prints a one-time link."
    )
    local.add_argument("slug")
    local.add_argument("--email", required=True)
    local.add_argument("--role", required=True, choices=_TENANT_ROLES)
    local.add_argument("--can-create-projects", action="store_true")

    reset_mfa = sub.add_parser(
        "reset-local-mfa", help="Remove the second factor of a local account and end its sessions."
    )
    reset_mfa.add_argument("--email", required=True)

    policy = sub.add_parser("mfa-policy", help="Require MFA for a tenant's local accounts (or not).")
    policy.add_argument("slug")
    required = policy.add_mutually_exclusive_group(required=True)
    required.add_argument("--required", dest="mfa_required", action="store_true")
    required.add_argument("--not-required", dest="mfa_required", action="store_false")

    members = sub.add_parser("members", help="List a tenant's members and their roles.")
    members.add_argument("slug")

    modules = sub.add_parser("modules", help="List the modules and their state for a tenant.")
    modules.add_argument("slug")
    for name, help_text in (
        ("enable-module", "Enable a module for a tenant."),
        ("disable-module", "Disable a module for a tenant (its data is kept)."),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("slug")
        command.add_argument("module", help="Module key (see the `modules` command).")
    return parser


def _resolve_user(conn: Connection, args: argparse.Namespace) -> object:
    if args.sub:
        issuer = (args.issuer or settings.OIDC_ISSUER_URL).strip()
        if not issuer:
            raise ValueError("--issuer is required when OIDC_ISSUER_URL is not set.")
        return provision_user(conn, issuer=issuer, subject=args.sub.strip())
    users = find_users_by_email(conn, args.email)
    if not users:
        raise ValueError(f"No user with email '{args.email}': they must sign in once, or use --sub.")
    if len(users) > 1:
        identities = "; ".join(", ".join(row["identities"]) for row in users)
        raise ValueError(f"Several users have email '{args.email}' ({identities}): use --sub and --issuer.")
    return users[0]["id"]


def _add_local_user(conn: Connection, args: argparse.Namespace) -> int:
    from backend.api.schemas.auth import check_email
    from backend.core import local_auth

    if not settings.LOCAL_AUTH_ENABLED:
        print("WARNING LOCAL_AUTH_ENABLED is false: the link works once local accounts are enabled.", file=sys.stderr)
    tenant = tenant_context_for_slug(conn, args.slug)
    row, notification = local_auth.invite(
        conn,
        tenant,
        email=check_email(args.email),
        tenant_role=TenantRole(args.role),
        can_create_projects=args.can_create_projects,
    )
    token = notification.link.split("#token=", 1)[1]
    print(f"Invited {row['email']} as {row['tenant_role']} of tenant '{args.slug}' (expires {row['expires_at']:%Y-%m-%d %H:%M} UTC).")
    print("One-time link (set the password there; do not share it elsewhere):")
    print(f"  {notification.link}")
    print(f"Token (for POST /api/v1/auth/invitations/accept): {token}")
    return 0


def _reset_local_mfa(conn: Connection, args: argparse.Namespace) -> int:
    from backend.core import local_auth
    from backend.db import local_accounts

    credential = local_accounts.credential_by_email(conn, args.email)
    if credential is None:
        raise ValueError(f"No local account with email '{args.email}'.")
    found = local_auth.reset_mfa(conn, credential.user_id)
    local_auth.audit_for_user(conn, credential.user_id, "auth.mfa_reset", details={"by": "cli", "had_factor": found})
    state = "removed" if found else "not set (sessions ended anyway)"
    print(f"Second factor of {credential.email} {state}; every session of the account was ended.")
    return 0


def _mfa_policy(conn: Connection, args: argparse.Namespace) -> int:
    from backend.db import local_accounts

    tenant = tenant_context_for_slug(conn, args.slug)
    with tenant_tx(conn, tenant):
        local_accounts.set_security_policy(conn, mfa_required=args.mfa_required)
        record_event(
            conn, "tenant.security_policy", f"tenant:{args.slug}", details={"mfa_required": args.mfa_required, "by": "cli"}
        )
    print(f"MFA is {'required' if args.mfa_required else 'not required'} for local accounts of tenant '{args.slug}'.")
    return 0


def _membership_command(conn: Connection, args: argparse.Namespace) -> int:
    tenant = tenant_context_for_slug(conn, args.slug)
    if args.command == "add-member":
        user_id = _resolve_user(conn, args)
        with tenant_tx(conn, tenant):
            row = upsert_tenant_membership(
                conn, user_id, TenantRole(args.role), can_create_projects=args.can_create_projects
            )
        print(f"User {row['user_id']} ({row['email'] or '-'}) is {row['tenant_role']} of tenant '{args.slug}'.")
        return 0
    if args.command == "map-role":
        with tenant_tx(conn, tenant):
            upsert_role_mapping(conn, args.idp_value, args.role, can_create_projects=args.can_create_projects)
        print(f"IdP value '{args.idp_value}' maps to {args.role} in tenant '{args.slug}'.")
        return 0
    with tenant_tx(conn, tenant, read_only=True):
        rows = list_tenant_members(conn)
    for row in rows:
        flag = " +create" if row["can_create_projects"] else ""
        print(
            f"{row['user_id']}  {row['tenant_role'] + flag:<20}{row['status']:<9}{row['managed_by']:<5}"
            f"{row['email'] or '-'}  ({len(row['project_roles'])} project role(s))"
        )
    return 0


def _module_command(conn: Connection, args: argparse.Namespace) -> int:
    from backend.db.audit import record_event
    from backend.db.modules import enabled_module_keys, module_overrides, set_module_enabled
    from backend.modules import registry

    tenant = tenant_context_for_slug(conn, args.slug)
    if args.command == "modules":
        with tenant_tx(conn, tenant, read_only=True):
            enabled, overrides = enabled_module_keys(conn), module_overrides(conn)
        for spec in registry.get_modules():
            source = "core" if spec.core else ("tenant" if spec.key in overrides else "default")
            state = "enabled" if spec.key in enabled else "disabled"
            print(f"{spec.key:<16}{state:<10}{source:<9}{spec.version:<9}{spec.name}")
        return 0
    wanted = args.command == "enable-module"
    with tenant_tx(conn, tenant):
        spec, previous = set_module_enabled(conn, args.module, wanted)
        if previous != wanted:
            record_event(
                conn,
                "tenant.manage_modules",
                f"module:{spec.key}",
                details={"enabled": wanted, "previous": previous, "via": "cli"},
            )
    print(f"Module '{spec.key}' is {'enabled' if wanted else 'disabled'} for tenant '{args.slug}'.")
    return 0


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
            if args.command in {"add-member", "map-role", "members"}:
                return _membership_command(conn, args)
            if args.command in {"modules", "enable-module", "disable-module"}:
                return _module_command(conn, args)
            if args.command == "add-local-user":
                return _add_local_user(conn, args)
            if args.command == "rename":
                row = set_tenant_name(conn, args.slug, args.name)
                print(f"Tenant '{row['slug']}' is now named '{row['name']}'.")
                return 0
            if args.command == "reset-local-mfa":
                return _reset_local_mfa(conn, args)
            if args.command == "mfa-policy":
                return _mfa_policy(conn, args)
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
