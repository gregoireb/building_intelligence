"""Tenant administration API (ADR 0002, plan step 12): members, tenant roles, IdP role mappings.

Users are shared across tenants; these endpoints only ever list users through the current
tenant's memberships (row-level security), so an admin sees their own tenant's members only.
Members appear on their first sign-in (the token asserts the tenant); there is no "invite"
endpoint. Use `python -m backend.tenants add-member` to grant a role before a first sign-in.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.authorization import AuthContext, require_permission
from backend.api.dependencies import RequestConnection
from backend.api.schemas.access import (
    AuditEvent,
    ProjectRoleEntry,
    RoleMapping,
    RoleMappingResponse,
    TenantMember,
    TenantMemberUpdate,
)
from backend.core.rbac import TenantRole
from backend.db.audit import MAX_PAGE_SIZE, list_events, record_event
from backend.db.database import iso_timestamp, json_value
from backend.db.memberships import (
    LastTenantAdminError,
    NotATenantMemberError,
    delete_role_mapping,
    get_tenant_membership,
    list_role_mappings,
    list_tenant_members,
    remove_tenant_member,
    update_tenant_membership,
    upsert_role_mapping,
)
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
ManageUsers = Annotated[AuthContext, Depends(require_permission("tenant.manage_users"))]
ManageRoles = Annotated[AuthContext, Depends(require_permission("tenant.manage_roles"))]
AuditRead = Annotated[AuthContext, Depends(require_permission("audit.read"))]


def _to_member(row: dict[str, Any]) -> TenantMember:
    return TenantMember(
        user_id=str(row["user_id"]),
        email=row.get("email"),
        display_name=row.get("display_name"),
        tenant_role=row["tenant_role"],
        can_create_projects=bool(row["can_create_projects"]),
        managed_by=row["managed_by"],
        status=row["status"],
        last_seen_at=iso_timestamp(row.get("last_seen_at")),
        project_roles=[ProjectRoleEntry.model_validate(item) for item in json_value(row.get("project_roles"), [])],
    )


def _to_mapping(row: dict[str, Any]) -> RoleMappingResponse:
    return RoleMappingResponse(
        idp_value=row["idp_value"],
        tenant_role=row["tenant_role"],
        can_create_projects=bool(row["can_create_projects"]),
        created_by=str(row["created_by"]) if row.get("created_by") else None,
        created_at=iso_timestamp(row.get("created_at")),
    )


def _parse_user_id(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc


def _members(conn: RequestConnection, auth: AuthContext) -> list[TenantMember]:
    with tenant_tx(conn, auth.tenant, read_only=True):
        return [_to_member(row) for row in list_tenant_members(conn)]


def _member(conn: RequestConnection, auth: AuthContext, user_id: UUID) -> TenantMember:
    for member in _members(conn, auth):
        if member.user_id == str(user_id):
            return member
    raise HTTPException(status_code=404, detail="User not found.")


# --------------------------------------------------------------------------- users


@router.get("/users", response_model=list[TenantMember])
def get_tenant_users(conn: RequestConnection, auth: ManageUsers) -> list[TenantMember]:
    """List the tenant's members with their tenant role and project roles."""
    return _members(conn, auth)


@router.get("/users/{user_id}", response_model=TenantMember)
def get_tenant_user(user_id: str, conn: RequestConnection, auth: ManageUsers) -> TenantMember:
    """One member of the tenant."""
    return _member(conn, auth, _parse_user_id(user_id))


@router.patch("/users/{user_id}", response_model=TenantMember)
def patch_tenant_user(
    user_id: str, payload: TenantMemberUpdate, conn: RequestConnection, auth: ManageRoles
) -> TenantMember:
    """Change a member's tenant role, project-creation flag or status (active/disabled).

    409 when the change would leave the tenant without an active tenant admin. A role set here
    is overridden at the member's next request if an IdP role mapping matches their token.
    """
    member_id = _parse_user_id(user_id)
    try:
        with tenant_tx(conn, auth.tenant):
            before = get_tenant_membership(conn, member_id)
            update_tenant_membership(
                conn,
                member_id,
                tenant_role=TenantRole(payload.tenant_role) if payload.tenant_role else None,
                can_create_projects=payload.can_create_projects,
                status=payload.status,
            )
            record_event(
                conn,
                "tenant.manage_roles",
                f"user:{member_id}",
                details={
                    "changes": payload.model_dump(exclude_none=True),
                    "before": {k: before[k] for k in ("tenant_role", "can_create_projects", "status")} if before else None,
                },
            )
    except NotATenantMemberError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc
    except LastTenantAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return _member(conn, auth, member_id)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_tenant_user(user_id: str, conn: RequestConnection, auth: ManageUsers) -> None:
    """Remove a member and their project roles (409 for the last tenant admin).

    While their token still asserts the tenant they come back as a plain member at the next
    sign-in: disable them (PATCH status=disabled) to keep them out.
    """
    member_id = _parse_user_id(user_id)
    try:
        with tenant_tx(conn, auth.tenant):
            remove_tenant_member(conn, member_id)
            record_event(conn, "tenant.manage_users", f"user:{member_id}", details={"change": "remove"})
    except NotATenantMemberError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc
    except LastTenantAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# --------------------------------------------------------------------------- IdP role mappings


@router.get("/role-mappings", response_model=list[RoleMappingResponse])
def get_role_mappings(conn: RequestConnection, auth: ManageRoles) -> list[RoleMappingResponse]:
    """IdP group/role claim values mapped to tenant roles."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        return [_to_mapping(row) for row in list_role_mappings(conn)]


@router.post("/role-mappings", response_model=RoleMappingResponse)
def post_role_mapping(payload: RoleMapping, conn: RequestConnection, auth: ManageRoles) -> RoleMappingResponse:
    """Create or replace the mapping of one IdP value (applies at each member's next request)."""
    try:
        with tenant_tx(conn, auth.tenant):
            row = upsert_role_mapping(
                conn, payload.idp_value, payload.tenant_role, can_create_projects=payload.can_create_projects
            )
            record_event(
                conn, "tenant.manage_roles", f"role_mapping:{payload.idp_value}", details=payload.model_dump()
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_mapping(row)


@router.delete("/role-mappings", status_code=status.HTTP_204_NO_CONTENT)
def delete_role_mapping_route(
    conn: RequestConnection,
    auth: ManageRoles,
    idp_value: Annotated[str, Query(min_length=1, description="The mapped IdP value (may contain '/').")],
) -> None:
    """Delete one mapping. Members whose role came from it fall back to `member` at their next request."""
    with tenant_tx(conn, auth.tenant):
        if not delete_role_mapping(conn, idp_value):
            raise HTTPException(status_code=404, detail="Role mapping not found.")
        record_event(conn, "tenant.manage_roles", f"role_mapping:{idp_value}", details={"change": "delete"})


# --------------------------------------------------------------------------- audit log


@router.get("/audit-events", response_model=list[AuditEvent])
def get_audit_events(
    conn: RequestConnection,
    auth: AuditRead,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
    before_id: Annotated[int | None, Query(ge=1, description="Next page: the smallest id already seen.")] = None,
    action: Annotated[str | None, Query(max_length=100)] = None,
    user_id: Annotated[str | None, Query()] = None,
    outcome: Annotated[str | None, Query(pattern="^(allowed|denied)$")] = None,
) -> list[AuditEvent]:
    """The tenant's audit log, newest first (tenant admins and auditors)."""
    user_filter = _parse_user_id(user_id) if user_id else None
    with tenant_tx(conn, auth.tenant, read_only=True):
        rows = list_events(
            conn, limit=limit, before_id=before_id, action=action, user_id=user_filter, outcome=outcome
        )
    return [
        AuditEvent(
            id=int(row["id"]),
            user_id=str(row["user_id"]) if row["user_id"] else None,
            email=row.get("email"),
            action=row["action"],
            resource=row["resource"],
            outcome=row["outcome"],
            at=iso_timestamp(row["at"]),
            request_id=row.get("request_id"),
            details=json_value(row.get("details"), {}),
        )
        for row in rows
    ]
