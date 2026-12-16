"""Project CRUD API routes."""

from __future__ import annotations

import logging

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status

from backend.api.authorization import (
    AuthContext,
    ProjectAccess,
    require_permission,
    require_project_permission,
    require_tenant_member,
)
from backend.api.dependencies import RequestConnection
from backend.api.schemas import ProjectCreate, ProjectResponse, ProjectUpdate
from backend.core.config import settings
from backend.core.rbac import ProjectRole
from backend.core.storage import delete_project as delete_project_files
from backend.db.database import (
    create_project,
    get_db_connection,
    get_project_with_file_count,
    iso_timestamp,
    list_projects,
    update_project,
)
from backend.db.audit import record_event
from backend.db.memberships import add_project_member
from backend.db.tenancy import TenantContext, tenant_tx
from backend.pipeline.orchestrator import embed_project_chunks, ingest_project_address

router = APIRouter(prefix="/api/v1/projects", tags=["projects"])
logger = logging.getLogger(__name__)


def _project_with_file_count(row: dict) -> ProjectResponse:
    file_count = int(row.get("file_count", 0))
    return ProjectResponse(
        id=int(row["id"]),
        name=str(row["name"]),
        description=row.get("description"),
        address=row.get("address"),
        created_at=iso_timestamp(row["created_at"]),
        file_count=file_count,
    )


def _embed_project_address_chunks(tenant: TenantContext, project_id: int) -> None:
    """Background job: embed the API chunks created during project creation.

    Receives the tenant explicitly (captured at enqueue time); the request is already over.
    """
    conn = get_db_connection()
    try:
        embed_project_chunks(project_id=project_id, conn=conn, tenant=tenant)
    except Exception as exc:
        logger.warning("Geoportail embedding failed for project %s: %s", project_id, exc)
    finally:
        conn.close()


@router.get("", response_model=list[ProjectResponse])
def get_projects(
    conn: RequestConnection, auth: Annotated[AuthContext, Depends(require_tenant_member())]
) -> list[ProjectResponse]:
    """List the projects visible to the caller, with a computed file count.

    Tenant admins and auditors see every project of the tenant; other users the projects where
    they hold a project role (all projects when AUTH_ENFORCEMENT is not `enforce`).
    """
    member_id = None if auth.sees_all_projects or settings.AUTH_ENFORCEMENT != "enforce" else auth.user_id
    with tenant_tx(conn, auth.tenant):
        rows = list_projects(conn, member_id=member_id)
    return [_project_with_file_count(row) for row in rows]


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def post_project(
    payload: ProjectCreate,
    background_tasks: BackgroundTasks,
    conn: RequestConnection,
    auth: Annotated[AuthContext, Depends(require_permission("projects.create"))],
) -> ProjectResponse:
    """Create a new project; the creator becomes its project manager."""
    tenant = auth.tenant
    with tenant_tx(conn, tenant):
        project_id = create_project(
            connection=conn,
            name=payload.name,
            description=payload.description,
            address=payload.address,
        )
        add_project_member(conn, project_id, auth.user_id, ProjectRole.PROJECT_MANAGER)
        record_event(conn, "projects.create", f"project:{project_id}", details={"name": payload.name})
    if payload.address and payload.address.strip():
        try:
            # Calls Geoportail outside any transaction; persists in its own tenant transaction.
            enrichment_result = ingest_project_address(
                project_id=project_id,
                address=payload.address,
                conn=conn,
                tenant=tenant,
                embed_vectors=False,
            )
            if enrichment_result.get("status") == "success" and int(enrichment_result.get("chunk_count", 0)) > 0:
                background_tasks.add_task(_embed_project_address_chunks, tenant, project_id)
        except Exception as exc:
            logger.warning("Geoportail enrichment failed for project %s: %s", project_id, exc)
    with tenant_tx(conn, tenant):
        with_count = get_project_with_file_count(conn, project_id)
    if with_count is None:
        raise HTTPException(status_code=500, detail="Project created but cannot be loaded.")
    return _project_with_file_count(with_count)


@router.get("/{project_id}", response_model=ProjectResponse)
def get_project_by_id(
    conn: RequestConnection, access: Annotated[ProjectAccess, Depends(require_project_permission("projects.read"))]
) -> ProjectResponse:
    """Return one project by id (404 for projects of other tenants or not visible to the caller)."""
    with tenant_tx(conn, access.tenant):
        with_count = get_project_with_file_count(conn, access.project_id)
    if with_count is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    return _project_with_file_count(with_count)


@router.patch("/{project_id}", response_model=ProjectResponse)
def patch_project(
    payload: ProjectUpdate,
    conn: RequestConnection,
    access: Annotated[ProjectAccess, Depends(require_project_permission("projects.update"))],
) -> ProjectResponse:
    """Update a project's name, description or address (no re-enrichment)."""
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is None:
        raise HTTPException(status_code=422, detail="name cannot be null.")
    with tenant_tx(conn, access.tenant):
        if not update_project(conn, access.project_id, changes):
            raise HTTPException(status_code=404, detail="Project not found.")
        record_event(conn, "projects.update", f"project:{access.project_id}", details={"fields": sorted(changes)})
        with_count = get_project_with_file_count(conn, access.project_id)
    return _project_with_file_count(with_count)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_by_id(
    conn: RequestConnection, access: Annotated[ProjectAccess, Depends(require_project_permission("projects.delete"))]
) -> None:
    """Delete one project (rows cascade, memberships included) and then its stored files."""
    with tenant_tx(conn, access.tenant):
        project = conn.execute("DELETE FROM projects WHERE id = %s RETURNING name", (access.project_id,)).fetchone()
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        record_event(conn, "projects.delete", f"project:{access.project_id}", details={"name": project["name"]})
    delete_project_files(access.tenant.tenant_id, access.project_id)
