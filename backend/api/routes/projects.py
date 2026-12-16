"""Project CRUD API routes."""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, status

from backend.api.dependencies import RequestConnection, TenantDep
from backend.api.schemas import ProjectCreate, ProjectResponse
from backend.core.storage import delete_project as delete_project_files
from backend.db.database import (
    create_project,
    get_db_connection,
    get_project,
    get_project_with_file_count,
    iso_timestamp,
    list_projects,
)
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
def get_projects(conn: RequestConnection, tenant: TenantDep) -> list[ProjectResponse]:
    """List the tenant's projects with a computed file count."""
    with tenant_tx(conn, tenant):
        rows = list_projects(conn)
    return [_project_with_file_count(row) for row in rows]


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def post_project(
    payload: ProjectCreate,
    background_tasks: BackgroundTasks,
    conn: RequestConnection,
    tenant: TenantDep,
) -> ProjectResponse:
    """Create a new project from name/description/address payload."""
    with tenant_tx(conn, tenant):
        project_id = create_project(
            connection=conn,
            name=payload.name,
            description=payload.description,
            address=payload.address,
        )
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
def get_project_by_id(project_id: int, conn: RequestConnection, tenant: TenantDep) -> ProjectResponse:
    """Return one project by id (404 for projects of other tenants)."""
    with tenant_tx(conn, tenant):
        with_count = get_project_with_file_count(conn, project_id)
    if with_count is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    return _project_with_file_count(with_count)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_by_id(project_id: int, conn: RequestConnection, tenant: TenantDep) -> None:
    """Delete one project (rows cascade) and then its stored files."""
    with tenant_tx(conn, tenant):
        if get_project(conn, project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        conn.execute("DELETE FROM projects WHERE id = %s", (project_id,))
    delete_project_files(tenant.tenant_id, project_id)
