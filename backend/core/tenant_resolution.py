"""Resolve the active tenant of an authenticated user (ADR 0001 rule 5, ADR 0002 "Tenant resolution").

The tenant is derived from the validated token only: the pair (`CurrentUser.issuer`, each value of
`CurrentUser.tenant_ids`) is looked up in `tenant_identities`. The `X-Tenant` request header (an
application tenant slug) may only *select* among the tenants asserted by the token; it never
grants access by itself. Paths and bodies never carry the tenant.

| Situation                                        | Result                              |
|--------------------------------------------------|-------------------------------------|
| exactly one active candidate, no header          | that tenant                         |
| header naming one of the active candidates       | that tenant                         |
| header naming anything else                      | 403                                 |
| several active candidates, no header             | 400 `tenant_selection_required`     |
| no candidate (unknown, unmapped or suspended)    | 403                                 |

Development mode (AUTH_ENABLED=false, refused outside ENVIRONMENT=dev/test): the tenant is
`AUTH_DEV_TENANT`; a header naming another tenant is refused.

Local accounts (tokens of LOCAL_AUTH_ISSUER): the candidates are the application tenant ids of
the token's `tenants` claim (the user's active memberships when the token was issued), still
active. The membership itself is re-checked on every request (`get_auth_context`): removing or
disabling a member takes effect immediately, not at token expiry.
"""

from __future__ import annotations

from typing import Any

from backend.core.auth import CurrentUser
from backend.core.config import settings
from backend.db.database import Connection
from backend.db.tenancy import TENANT_SLUG_RE, find_tenants_by_ids, find_tenants_for_identity, get_tenant_by_slug


class TenantAccessDeniedError(Exception):
    """No usable tenant for this token (maps to HTTP 403). The message is safe to return."""


class TenantSelectionRequiredError(Exception):
    """The token asserts several tenants and no `X-Tenant` header selects one (HTTP 400)."""

    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        super().__init__("Several tenants are available: select one with the X-Tenant header.")
        self.tenants = [{"slug": str(row["slug"]), "name": str(row["name"])} for row in candidates]
        self.candidates = [tenant["slug"] for tenant in self.tenants]


_DENIED = "No access to a tenant with this identity."


def available_tenants(conn: Connection, user: CurrentUser) -> list[dict[str, Any]]:
    """Active tenants the caller may select (`id`, `slug`, `name`, `status`), by slug.

    Exactly the candidates `resolve_tenant` chooses from: the tenants asserted by the token (or
    the development tenant when AUTH_ENABLED is false). Empty when there is none.
    """
    if not settings.AUTH_ENABLED:
        if settings.is_strict_environment:
            return []
        tenant = get_tenant_by_slug(conn, settings.AUTH_DEV_TENANT)
        return [tenant] if tenant is not None and tenant["status"] == "active" else []
    if not user.issuer or not user.tenant_ids:
        return []
    if user.auth_method == "local":
        rows = find_tenants_by_ids(conn, user.tenant_ids)
    else:
        rows = find_tenants_for_identity(conn, user.issuer, user.tenant_ids)
    return [row for row in rows if row["status"] == "active"]


def resolve_tenant(conn: Connection, user: CurrentUser, requested_slug: str | None) -> dict[str, Any]:
    """Return the active tenant row (`id`, `slug`, `name`, `status`) for this request.

    Raises:
        TenantAccessDeniedError: unknown, unmapped, suspended or not-asserted tenant.
        TenantSelectionRequiredError: several candidates and no `X-Tenant` header.
    """
    requested = (requested_slug or "").strip() or None
    if requested is not None and not TENANT_SLUG_RE.match(requested):
        raise TenantAccessDeniedError(_DENIED)

    if not settings.AUTH_ENABLED:
        if settings.is_strict_environment:  # also refused at startup; never trust it per request
            raise TenantAccessDeniedError(_DENIED)
        tenant = get_tenant_by_slug(conn, settings.AUTH_DEV_TENANT)
        if tenant is None or tenant["status"] != "active" or requested not in {None, tenant["slug"]}:
            raise TenantAccessDeniedError(_DENIED)
        return tenant

    if not user.issuer or not user.tenant_ids:
        raise TenantAccessDeniedError("The access token carries no tenant.")
    candidates = available_tenants(conn, user)
    if requested is not None:
        for row in candidates:
            if row["slug"] == requested:
                return row
        raise TenantAccessDeniedError(_DENIED)
    if not candidates:
        raise TenantAccessDeniedError(_DENIED)
    if len(candidates) > 1:
        raise TenantSelectionRequiredError(candidates)
    return candidates[0]
