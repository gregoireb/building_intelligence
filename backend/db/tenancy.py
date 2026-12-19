"""Tenant context and tenant-scoped transactions (ADR 0001).

Every access to tenant-owned tables runs inside `tenant_tx`: one short, explicit transaction
that sets `app.tenant_id` (and `app.user_id`, `app.all_projects_reason`) with
`set_config(..., true)`. Row-level security policies read them through `app_current_tenant()`,
`app_current_user()` and `app_all_projects_reason()`; the settings vanish at COMMIT/ROLLBACK, so a
connection never carries a tenant from one unit of work to the next.

Project rows (`projects` and the tables carrying `project_id`) are further restricted to the
projects the user is a member of, unless the user holds a tenant-wide role or the context
declares that it sees every project (`TenantContext.all_projects`, e.g. `tenant.for_job(...)` in
background jobs). A context without user and without that declaration sees no project row. Connections stay in
autocommit mode outside `tenant_tx` and must never hold a transaction across slow work (LLM
calls, connector runs, embedding).

This module also holds the shared-table helpers: tenant lookup (the `tenant_lookup_*` SECURITY
DEFINER functions of migration 0015: the runtime role cannot list `tenants` nor read
`tenant_identities`), JIT user provisioning (`users`,
`user_identities`) and the owner-only tenant administration used by `python -m backend.tenants`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from psycopg.pq import TransactionStatus

from backend.db.database import Connection

TENANT_SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
DEFAULT_TENANT_SLUG = "default"
TENANT_NAME_MAX_LENGTH = 200  # CHECK constraint of migration core/0011


@dataclass(frozen=True, slots=True)
class TenantContext:
    """The tenant (and acting user) a unit of work runs for.

    Built from the authenticated request (`backend.api.dependencies.get_tenant_context`) and
    passed explicitly to background jobs and agent tools; never derived from request paths,
    bodies or model output.
    """

    tenant_id: UUID
    slug: str = ""
    user_id: UUID | None = None  # None for system work on behalf of a tenant
    # Why this unit of work sees every project of the tenant whatever the user's project
    # memberships (project RLS, migration 0015), e.g. "job:ingestion". None: membership rules.
    all_projects: str | None = None

    def for_job(self, name: str) -> TenantContext:
        """The same tenant (and user) for a background job that works on any project of it."""
        return replace(self, all_projects=f"job:{name}")


class TenantNotFoundError(LookupError):
    """Raised when a tenant slug does not exist."""


@contextmanager
def tenant_tx(
    conn: Connection,
    tenant: TenantContext,
    *,
    read_only: bool = False,
    statement_timeout_ms: int | None = None,
) -> Iterator[Connection]:
    """Run statements in one transaction scoped to `tenant` (row-level security).

    Parameters:
        conn: An autocommit connection with no open transaction. Nesting is refused so a
            tenant can never be switched inside a transaction.
        tenant: Tenant (and user) for the transaction.
        read_only: Start a READ ONLY transaction (agent tools).
        statement_timeout_ms: Transaction-local per-statement timeout.

    `tenant.all_projects` (a non-empty reason) lifts the project-membership policies for the
    transaction; the tenant boundary always applies.
    """
    if conn.info.transaction_status != TransactionStatus.IDLE:
        msg = "tenant_tx needs an idle connection: it cannot be nested or run inside another transaction."
        raise RuntimeError(msg)
    if not isinstance(tenant, TenantContext):
        msg = f"tenant_tx needs a TenantContext, got {type(tenant).__name__}."
        raise TypeError(msg)
    if tenant.all_projects is not None and not tenant.all_projects.strip():
        raise ValueError("TenantContext.all_projects must be a non-empty reason or None.")
    with conn.transaction():
        if read_only:
            conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SELECT set_config('app.tenant_id', %s, true), set_config('app.user_id', %s, true), "
            "set_config('app.all_projects_reason', %s, true)",
            (str(tenant.tenant_id), str(tenant.user_id) if tenant.user_id else "", tenant.all_projects or ""),
        )
        if statement_timeout_ms is not None:
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(statement_timeout_ms)),))
        yield conn


# --------------------------------------------------------------------------- tenant lookup


def get_tenant_by_slug(conn: Connection, slug: str) -> dict[str, Any] | None:
    """Read one tenant (`id`, `slug`, `name`, `status`) by slug (`tenant_lookup_by_slug`)."""
    return conn.execute("SELECT id, slug, name, status, created_at FROM tenant_lookup_by_slug(%s)", (slug,)).fetchone()


def get_current_tenant(conn: Connection) -> dict[str, Any] | None:
    """The transaction's tenant row (inside `tenant_tx`; RLS shows the runtime role no other)."""
    return conn.execute(
        "SELECT id, slug, name, status, created_at FROM tenants WHERE id = app_current_tenant()"
    ).fetchone()


def tenant_context_for_slug(conn: Connection, slug: str, user_id: UUID | None = None) -> TenantContext:
    """Build a TenantContext for an existing tenant (system jobs, eval harness, tests)."""
    row = get_tenant_by_slug(conn, slug)
    if row is None:
        msg = f"Tenant '{slug}' does not exist."
        raise TenantNotFoundError(msg)
    return TenantContext(tenant_id=row["id"], slug=str(row["slug"]), user_id=user_id)


def find_tenants_for_identity(conn: Connection, issuer: str, external_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Tenants mapped to (`issuer`, any of `external_ids`) in `tenant_identities`, by slug."""
    if not issuer or not external_ids:
        return []
    return conn.execute(
        "SELECT id, slug, name, status FROM tenant_lookup_by_identity(%s, %s) ORDER BY slug", (issuer, list(external_ids))
    ).fetchall()


def find_tenants_by_ids(conn: Connection, tenant_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Tenants whose id is among `tenant_ids` (local-account tokens), by slug. Invalid ids are ignored."""
    ids: list[UUID] = []
    for value in tenant_ids:
        try:
            ids.append(UUID(str(value)))
        except ValueError:
            continue
    if not ids:
        return []
    return conn.execute("SELECT id, slug, name, status FROM tenant_lookup_by_ids(%s) ORDER BY slug", (ids,)).fetchall()


def rename_current_tenant(conn: Connection, name: str) -> dict[str, Any] | None:
    """Rename the transaction's tenant (runtime role, inside `tenant_tx`); its new row.

    Goes through the SECURITY DEFINER function `tenant_set_name` (migration 0011): the runtime
    role cannot write `tenants`, and the function only updates the row of `app_current_tenant()`.
    """
    cleaned = validate_tenant_name(name)
    return conn.execute("SELECT id, slug, name FROM tenant_set_name(%s)", (cleaned,)).fetchone()


# --------------------------------------------------------------------------- users


def provision_user(
    conn: Connection,
    *,
    issuer: str,
    subject: str,
    email: str | None = None,
    display_name: str | None = None,
) -> UUID:
    """Return the user id for (`issuer`, `subject`), creating the user on first sight (JIT).

    Profile fields are refreshed from the token; `last_seen_at` at most every 5 minutes, so a
    request normally costs one indexed read. Concurrent first requests are serialized with a
    transaction-level advisory lock on the identity.
    """
    with conn.transaction():
        row = _touch_user(conn, issuer, subject, email, display_name)
        if row is not None:
            return row
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"user-identity\n{issuer}\n{subject}",)
        )
        row = _touch_user(conn, issuer, subject, email, display_name)
        if row is not None:
            return row
        user_id = conn.execute(
            "INSERT INTO users (email, display_name) VALUES (%s, %s) RETURNING id", (email, display_name)
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO user_identities (issuer, subject, user_id) VALUES (%s, %s, %s)",
            (issuer, subject, user_id),
        )
        return user_id


def find_users_by_email(conn: Connection, email: str) -> list[dict[str, Any]]:
    """Users whose email matches (case-insensitive), with their identities. Owner/CLI use only:
    the API never looks users up outside a tenant's memberships."""
    return conn.execute(
        """
        SELECT u.id, u.email, u.display_name,
               COALESCE(array_agg(i.issuer || ' ' || i.subject) FILTER (WHERE i.issuer IS NOT NULL), '{}') AS identities
        FROM users u
        LEFT JOIN user_identities i ON i.user_id = u.id
        WHERE lower(u.email) = lower(%s)
        GROUP BY u.id
        ORDER BY u.created_at
        """,
        (email.strip(),),
    ).fetchall()


def _touch_user(
    conn: Connection, issuer: str, subject: str, email: str | None, display_name: str | None
) -> UUID | None:
    row = conn.execute(
        "SELECT user_id FROM user_identities WHERE issuer = %s AND subject = %s", (issuer, subject)
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        """
        UPDATE users
        SET email = %s, display_name = %s, last_seen_at = now()
        WHERE id = %s
          AND (email IS DISTINCT FROM %s OR display_name IS DISTINCT FROM %s
               OR last_seen_at < now() - interval '5 minutes')
        """,
        (email, display_name, row["user_id"], email, display_name),
    )
    return row["user_id"]


# --------------------------------------------------------------------------- administration
# These write `tenants` / `tenant_identities`, which the runtime role cannot: connect as the
# owner role (DATABASE_MIGRATION_URL) or a superuser.


def validate_tenant_slug(slug: str) -> str:
    """Return `slug` if it is a valid tenant slug (lowercase letters, digits, inner hyphens)."""
    if not TENANT_SLUG_RE.match(slug or ""):
        msg = f"Invalid tenant slug '{slug}': use 1-63 lowercase letters, digits or inner hyphens."
        raise ValueError(msg)
    return slug


def validate_tenant_name(name: str) -> str:
    """Return the trimmed display name, or raise ValueError when blank or too long."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("Tenant name must not be empty.")
    if len(cleaned) > TENANT_NAME_MAX_LENGTH:
        msg = f"Tenant name must be at most {TENANT_NAME_MAX_LENGTH} characters."
        raise ValueError(msg)
    return cleaned


def create_tenant(conn: Connection, slug: str, name: str | None = None) -> dict[str, Any]:
    """Insert a tenant and return it. The display name defaults to the slug."""
    validate_tenant_slug(slug)
    display_name = validate_tenant_name(name) if name is not None else slug
    return conn.execute(
        "INSERT INTO tenants (slug, name) VALUES (%s, %s) RETURNING id, slug, name, status, created_at",
        (slug, display_name),
    ).fetchone()


def set_tenant_name(conn: Connection, slug: str, name: str) -> dict[str, Any]:
    """Rename the tenant `slug` (owner role, tenant CLI) and return its row."""
    row = conn.execute(
        "UPDATE tenants SET name = %s WHERE slug = %s RETURNING id, slug, name, status",
        (validate_tenant_name(name), slug),
    ).fetchone()
    if row is None:
        msg = f"Tenant '{slug}' does not exist."
        raise TenantNotFoundError(msg)
    return row


def add_tenant_identity(conn: Connection, slug: str, issuer: str, external_id: str) -> None:
    """Map (`issuer`, `external_id`) from tokens to the tenant `slug`."""
    if not issuer.strip() or not external_id.strip():
        raise ValueError("issuer and external id must not be empty.")
    tenant = get_tenant_by_slug(conn, slug)
    if tenant is None:
        msg = f"Tenant '{slug}' does not exist."
        raise TenantNotFoundError(msg)
    conn.execute(
        "INSERT INTO tenant_identities (tenant_id, issuer, external_id) VALUES (%s, %s, %s)",
        (tenant["id"], issuer.strip(), external_id.strip()),
    )


def set_tenant_status(conn: Connection, slug: str, status: str) -> None:
    """Set a tenant `active` or `suspended` (suspended tenants get 403 on every request)."""
    if status not in {"active", "suspended"}:
        raise ValueError("status must be 'active' or 'suspended'.")
    if conn.execute("UPDATE tenants SET status = %s WHERE slug = %s", (status, slug)).rowcount != 1:
        msg = f"Tenant '{slug}' does not exist."
        raise TenantNotFoundError(msg)


def list_tenants(conn: Connection) -> list[dict[str, Any]]:
    """Tenants with their identity mappings (`issuer` -> `external_id` pairs)."""
    return conn.execute(
        """
        SELECT t.id, t.slug, t.name, t.status,
               COALESCE(array_agg(i.issuer || ' ' || i.external_id ORDER BY i.issuer, i.external_id)
                        FILTER (WHERE i.issuer IS NOT NULL), '{}') AS identities
        FROM tenants t
        LEFT JOIN tenant_identities i ON i.tenant_id = t.id
        GROUP BY t.id
        ORDER BY t.slug
        """
    ).fetchall()
