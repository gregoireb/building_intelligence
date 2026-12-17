"""Current user endpoints: identity (`/me`) and access summary (`/me/access`)."""

from __future__ import annotations

import logging
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends
from pydantic import Field

from backend.api.authorization import AuthContext, require_identity, require_tenant_member
from backend.api.dependencies import CurrentUserDep, RequestConnection
from backend.api.schemas.access import MeAccess, ProjectPermissions, TenantOption, TenantSummary
from backend.core.auth import CurrentUser
from backend.core.config import settings
from backend.core.tenant_resolution import available_tenants
from backend.db.database import Connection, get_db_connection
from backend.db.local_accounts import session_active
from backend.db.modules import enabled_module_keys
from backend.db.memberships import project_roles_for_user
from backend.db.tenancy import tenant_tx

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["auth"])


class Me(CurrentUser):
    """The authenticated user and the tenants they may select."""

    available_tenants: list[TenantOption] = Field(
        default_factory=list,
        description="Active tenants asserted by the token ({slug, name}); empty when none or unavailable.",
    )


def _tenant_options(conn: Connection, user: CurrentUser) -> list[TenantOption]:
    if user.auth_method == "local" and not session_active(conn, user.claims.get("sid", ""), user.sub):
        return []  # ended session: identity only, no tenant data
    return [TenantOption(slug=str(row["slug"]), name=str(row["name"])) for row in available_tenants(conn, user)]


@router.get("/me", response_model=Me)
def get_me(user: Annotated[CurrentUser, Depends(require_identity())]) -> Me:
    """Return the authenticated user (the fixed dev user when AUTH_ENABLED is false).

    `available_tenants` lists the tenants the token lets the user select with `X-Tenant`. It is
    best effort: `/me` answers from the token alone when the database is unreachable.
    """
    try:
        with get_db_connection() as conn:
            options = _tenant_options(conn, user)
    except psycopg.OperationalError as exc:
        logger.warning("Database unavailable, /me without available_tenants: %s", exc.__class__.__name__)
        options = []
    return Me(**user.model_dump(), available_tenants=options)


@router.get("/me/access", response_model=MeAccess)
def get_my_access(
    conn: RequestConnection,
    user: CurrentUserDep,
    auth: Annotated[AuthContext, Depends(require_tenant_member())],
) -> MeAccess:
    """Tenant role, tenant-level and per-project permissions, and enabled modules of the caller.

    Lists every project visible to the caller (all projects for tenant admins and auditors),
    and the tenants the caller may switch to. Built from `backend.core.rbac`, the same matrix
    the backend enforces.
    """
    tenants = _tenant_options(conn, user)
    with tenant_tx(conn, auth.tenant, read_only=True):
        roles = project_roles_for_user(conn, auth.user_id)
        project_ids = (
            [int(row["id"]) for row in conn.execute("SELECT id FROM projects ORDER BY id").fetchall()]
            if auth.sees_all_projects
            else sorted(roles)
        )
        modules = enabled_module_keys(conn)
    current_name = next((t.name for t in tenants if t.slug == auth.tenant.slug), auth.tenant.slug)
    return MeAccess(
        user_id=str(auth.user_id),
        tenant=TenantSummary(id=str(auth.tenant_id), slug=auth.tenant.slug, name=current_name),
        tenant_role=auth.tenant_role.value,
        can_create_projects=auth.can_create_projects,
        managed_by=auth.managed_by,
        enforcement=settings.AUTH_ENFORCEMENT,
        permissions=sorted(auth.permissions),
        projects=[
            ProjectPermissions(
                project_id=project_id,
                project_role=roles[project_id].value if project_id in roles else None,
                permissions=sorted(auth.project_permissions(roles.get(project_id)) - auth.permissions),
            )
            for project_id in project_ids
        ],
        available_tenants=tenants,
        modules=sorted(modules),
    )
