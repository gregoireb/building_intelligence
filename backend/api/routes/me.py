"""Current user endpoints: identity (`/me`) and access summary (`/me/access`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from backend.api.authorization import AuthContext, require_identity, require_tenant_member
from backend.api.dependencies import RequestConnection
from backend.api.schemas.access import MeAccess, ProjectPermissions, TenantSummary
from backend.core.auth import CurrentUser
from backend.core.config import settings
from backend.db.modules import enabled_module_keys
from backend.db.memberships import project_roles_for_user
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1", tags=["auth"])


@router.get("/me", response_model=CurrentUser)
def get_me(user: Annotated[CurrentUser, Depends(require_identity())]) -> CurrentUser:
    """Return the authenticated user (the fixed dev user when AUTH_ENABLED is false)."""
    return user


@router.get("/me/access", response_model=MeAccess)
def get_my_access(
    conn: RequestConnection, auth: Annotated[AuthContext, Depends(require_tenant_member())]
) -> MeAccess:
    """Tenant role, tenant-level and per-project permissions, and enabled modules of the caller.

    Lists every project visible to the caller (all projects for tenant admins and auditors).
    Built from `backend.core.rbac`, the same matrix the backend enforces.
    """
    with tenant_tx(conn, auth.tenant, read_only=True):
        roles = project_roles_for_user(conn, auth.user_id)
        project_ids = (
            [int(row["id"]) for row in conn.execute("SELECT id FROM projects ORDER BY id").fetchall()]
            if auth.sees_all_projects
            else sorted(roles)
        )
        modules = enabled_module_keys(conn)
    return MeAccess(
        user_id=str(auth.user_id),
        tenant=TenantSummary(id=str(auth.tenant_id), slug=auth.tenant.slug),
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
        modules=sorted(modules),
    )
