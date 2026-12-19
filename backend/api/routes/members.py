"""Project membership API (ADR 0002, plan step 12): who holds which role on a project."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from backend.api.authorization import ProjectAccess, project_resource, require_project_permission
from backend.api.dependencies import RequestConnection
from backend.api.pagination import PageRequest, page_params
from backend.api.schemas.access import ProjectMember, ProjectMemberCreate, ProjectMemberUpdate
from backend.core.rbac import ProjectRole
from backend.db.audit import record_event
from backend.db.database import Connection, iso_timestamp
from backend.db.memberships import (
    AlreadyAProjectMemberError,
    NotATenantMemberError,
    add_project_member,
    get_project_member,
    list_project_members,
    remove_project_member,
    set_project_role,
)
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/projects/{project_id}/members", tags=["members"])
ManageMembers = Annotated[ProjectAccess, Depends(require_project_permission("projects.manage_members"))]


def _to_member(row: dict[str, Any]) -> ProjectMember:
    return ProjectMember(
        user_id=str(row["user_id"]),
        email=row.get("email"),
        display_name=row.get("display_name"),
        project_role=row["project_role"],
        tenant_role=row["tenant_role"],
        status=row["status"],
        granted_by=str(row["granted_by"]) if row.get("granted_by") else None,
        granted_at=iso_timestamp(row["granted_at"]),
    )


def _parse_user_id(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc


def _member_id_by_email(conn: Connection, email: str) -> UUID:
    """The tenant member with this email (case-insensitive); RLS limits the lookup to the tenant."""
    rows = conn.execute(
        "SELECT m.user_id FROM tenant_memberships m JOIN users u ON u.id = m.user_id "
        "WHERE lower(u.email) = lower(%s) LIMIT 2",
        (email.strip(),),
    ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail="No member of this tenant has this email.")
    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="Several members of this tenant share this email: use the user id.")
    return UUID(str(rows[0]["user_id"]))


MembersPage = Annotated[PageRequest, Depends(page_params("project_members", ("str", "uuid")))]


@router.get("", response_model=list[ProjectMember])
def get_project_members(
    request: Request,
    response: Response,
    conn: RequestConnection,
    access: Annotated[ProjectAccess, Depends(require_project_permission("projects.read"))],
    page: MembersPage,
) -> list[ProjectMember]:
    """List the project's members and roles by name (visible to everyone who can see the project).

    Keyset-paginated (`limit`, `cursor`; next page in the X-Next-Cursor header).
    """
    with tenant_tx(conn, access.tenant, read_only=True):
        rows = list_project_members(conn, access.project_id, limit=page.fetch_limit, after=page.after)
    rows = page.finish(rows, lambda row: (row["sort_key"], row["user_id"]), request, response)
    return [_to_member(row) for row in rows]


@router.post("", response_model=ProjectMember, status_code=status.HTTP_201_CREATED)
def post_project_member(payload: ProjectMemberCreate, conn: RequestConnection, access: ManageMembers) -> ProjectMember:
    """Give a member of the tenant a role on the project, by user id or email.

    404 for users outside the tenant (or an email no member has), 409 when the user already has a
    role on the project or when several members share the email.
    """
    user_id = _parse_user_id(payload.user_id) if payload.user_id is not None else None
    try:
        with tenant_tx(conn, access.tenant):
            if user_id is None:
                user_id = _member_id_by_email(conn, str(payload.email))
            add_project_member(conn, access.project_id, user_id, ProjectRole(payload.project_role))
            row = get_project_member(conn, access.project_id, user_id)
            record_event(
                conn,
                "projects.manage_members",
                project_resource(access.project_id, f"member:{user_id}"),
                details={"change": "add", "project_role": payload.project_role},
            )
    except NotATenantMemberError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc
    except AlreadyAProjectMemberError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _to_member(row)


@router.patch("/{user_id}", response_model=ProjectMember)
def patch_project_member(
    user_id: str, payload: ProjectMemberUpdate, conn: RequestConnection, access: ManageMembers
) -> ProjectMember:
    """Change a member's project role."""
    member_id = _parse_user_id(user_id)
    with tenant_tx(conn, access.tenant):
        before = get_project_member(conn, access.project_id, member_id)
        if before is None or not set_project_role(conn, access.project_id, member_id, ProjectRole(payload.project_role)):
            raise HTTPException(status_code=404, detail="Project member not found.")
        row = get_project_member(conn, access.project_id, member_id)
        record_event(
            conn,
            "projects.manage_members",
            project_resource(access.project_id, f"member:{member_id}"),
            details={"change": "update", "from": before["project_role"], "project_role": payload.project_role},
        )
    return _to_member(row)


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_member(user_id: str, conn: RequestConnection, access: ManageMembers) -> None:
    """Remove a member's role on the project (their files and chat history stay)."""
    member_id = _parse_user_id(user_id)
    with tenant_tx(conn, access.tenant):
        if not remove_project_member(conn, access.project_id, member_id):
            raise HTTPException(status_code=404, detail="Project member not found.")
        record_event(
            conn,
            "projects.manage_members",
            project_resource(access.project_id, f"member:{member_id}"),
            details={"change": "remove"},
        )
