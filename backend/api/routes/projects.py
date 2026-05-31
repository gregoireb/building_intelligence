"""Project CRUD API routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from backend.api.schemas import ProjectCreate, ProjectResponse
from backend.core.storage import delete_project as delete_project_files
from backend.db.database import (
    create_project,
    get_db_connection,
    get_project,
    get_project_with_file_count,
    list_projects,
)

router = APIRouter(prefix="/api/v1/projects", tags=["projects"])


def _project_with_file_count(row: dict) -> ProjectResponse:
    file_count = int(row.get("file_count", 0))
    return ProjectResponse(
        id=int(row["id"]),
        name=str(row["name"]),
        description=row.get("description"),
        address=row.get("address"),
        created_at=str(row["created_at"]),
        file_count=file_count,
    )


@router.get("", response_model=list[ProjectResponse])
def get_projects() -> list[ProjectResponse]:
    """List every project with a computed file count."""
    conn = get_db_connection()
    try:
        return [_project_with_file_count(row) for row in list_projects(conn)]
    finally:
        conn.close()


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def post_project(payload: ProjectCreate) -> ProjectResponse:
    """Create a new project from name/description/address payload."""
    conn = get_db_connection()
    try:
        project_id = create_project(
            connection=conn,
            name=payload.name,
            description=payload.description,
            address=payload.address,
        )
        row = get_project(conn, project_id)
        if row is None:
            raise HTTPException(status_code=500, detail="Project created but cannot be loaded.")
        with_count = get_project_with_file_count(conn, project_id)
        if with_count is None:
            raise HTTPException(status_code=500, detail="Project created but count query failed.")
        return _project_with_file_count(with_count)
    finally:
        conn.close()


@router.get("/{project_id}", response_model=ProjectResponse)
def get_project_by_id(project_id: int) -> ProjectResponse:
    """Return one project by id."""
    conn = get_db_connection()
    try:
        with_count = get_project_with_file_count(conn, project_id)
        if with_count is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        return _project_with_file_count(with_count)
    finally:
        conn.close()


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_by_id(project_id: int) -> None:
    """Delete one project and remove its persisted files directory."""
    conn = get_db_connection()
    try:
        row = get_project(conn, project_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        delete_project_files(project_id)
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
    finally:
        conn.close()
