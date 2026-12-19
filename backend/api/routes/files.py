"""File upload/list/status/delete API routes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, Response, UploadFile, status

from backend.api.authorization import ProjectAccess, project_resource, require_project_permission
from backend.api.dependencies import RequestConnection, upload_rate_limit
from backend.api.pagination import PageRequest, page_params
from backend.api.schemas import FileResponse, PipelineStatus
from backend.core.config import settings
from backend.db.audit import record_event
from backend.core.storage import (
    UploadRejectedError,
    commit_upload,
    delete_file,
    delete_legacy_file,
    discard_upload,
    save_upload,
)
from backend.db.database import (
    allocate_file_id,
    create_file,
    get_db_connection,
    get_file,
    iso_timestamp,
    list_files,
    list_pipeline_runs,
)
from backend.db.tenancy import TenantContext, tenant_tx
from backend.pipeline.orchestrator import ingest_file

router = APIRouter(prefix="/api/v1/projects/{project_id}/files", tags=["files"])
logger = logging.getLogger(__name__)


def _to_file_response(row: dict) -> FileResponse:
    return FileResponse(
        id=int(row["id"]),
        project_id=int(row["project_id"]),
        filename=str(row["filename"]),
        file_type=str(row["file_type"]),
        status=str(row["status"]),
        created_at=iso_timestamp(row["created_at"]),
        uploaded_by=str(row["uploaded_by"]) if row.get("uploaded_by") else None,
    )


async def _run_ingestion_task(tenant: TenantContext, project_id: int, file_id: int, file_path: str) -> None:
    """Background job: ingest one stored file. The tenant is passed explicitly at enqueue time."""
    conn = get_db_connection()
    try:
        await ingest_file(
            project_id=project_id, file_id=file_id, file_path=Path(file_path), conn=conn, tenant=tenant
        )
    finally:
        conn.close()


FilesRead = Annotated[ProjectAccess, Depends(require_project_permission("files.read"))]


@router.post(
    "",
    response_model=FileResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(upload_rate_limit)],
)
async def upload_file(
    background_tasks: BackgroundTasks,
    conn: RequestConnection,
    access: Annotated[ProjectAccess, Depends(require_project_permission("files.upload"))],
    uploaded_file: UploadFile = File(...),
) -> FileResponse:
    """Upload one PDF/IFC file and trigger async ingestion pipeline for that file.

    The name is sanitized, the size capped by MAX_UPLOAD_SIZE_MB, the extension checked against
    ALLOWED_UPLOAD_EXTENSIONS and the content against its magic bytes. The file is stored under
    `tenants/<tenant>/projects/<project>/files/<file id>_<name>`.
    """
    tenant, project_id = access.tenant, access.project_id

    # Streaming the body can be slow: no transaction is open meanwhile.
    try:
        staged = await save_upload(
            tenant.tenant_id,
            project_id,
            uploaded_file.filename or "",
            uploaded_file.read,
            max_bytes=settings.max_upload_size_bytes,
            allowed_extensions=settings.ALLOWED_UPLOAD_EXTENSIONS,
            chunk_size=settings.UPLOAD_CHUNK_SIZE_BYTES,
            max_filename_length=settings.MAX_FILENAME_LENGTH,
        )
    except UploadRejectedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    finally:
        await uploaded_file.close()

    storage_key: str | None = None
    try:
        with tenant_tx(conn, tenant):
            file_id = allocate_file_id(conn)
            storage_key, file_path = commit_upload(staged, file_id)
            create_file(
                connection=conn,
                project_id=project_id,
                filename=staged.filename,
                file_type=Path(staged.filename).suffix.lower().lstrip(".") or "unknown",
                storage_key=storage_key,
                status="pending",
                file_id=file_id,
                sha256=staged.sha256,
            )
            created_row = get_file(conn, project_id, file_id)
            record_event(
                conn,
                "files.upload",
                project_resource(project_id, f"file:{file_id}"),
                details={"filename": staged.filename},
            )
    except psycopg.errors.ForeignKeyViolation as exc:  # project deleted meanwhile
        discard_upload(staged, storage_key)
        raise HTTPException(status_code=404, detail="Project not found.") from exc
    except BaseException:
        discard_upload(staged, storage_key)
        raise
    if created_row is None:
        raise HTTPException(status_code=500, detail="File created but cannot be loaded.")

    background_tasks.add_task(_run_ingestion_task, tenant, project_id, file_id, str(file_path))
    return _to_file_response(dict(created_row))


FilesPage = Annotated[PageRequest, Depends(page_params("files", ("datetime", "int")))]


@router.get("", response_model=list[FileResponse])
def get_project_files(
    request: Request, response: Response, conn: RequestConnection, access: FilesRead, page: FilesPage
) -> list[FileResponse]:
    """List the files of one project, newest first (keyset-paginated: `limit`, `cursor`)."""
    with tenant_tx(conn, access.tenant):
        rows = list_files(conn, access.project_id, limit=page.fetch_limit, after=page.after)
    rows = page.finish(rows, lambda row: (row["created_at"], row["id"]), request, response)
    return [_to_file_response(row) for row in rows]


@router.get("/{file_id}/status", response_model=PipelineStatus)
def get_pipeline_status(file_id: int, conn: RequestConnection, access: FilesRead) -> PipelineStatus:
    """Return latest pipeline status for one project file."""
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        if get_file(conn, project_id, file_id) is None:
            raise HTTPException(status_code=404, detail="File not found.")
        runs = list_pipeline_runs(conn, project_id=project_id, file_id=file_id)
    if not runs:
        return PipelineStatus(
            file_id=file_id,
            status="pending",
            chunk_count=0,
            error_msg="",
            run_at="",
        )
    latest = runs[0]
    return PipelineStatus(
        file_id=file_id,
        status=str(latest["status"]),
        chunk_count=int(latest["chunk_count"]),
        error_msg=str(latest["error_msg"] or ""),
        run_at=iso_timestamp(latest["run_at"]),
    )


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_file(
    file_id: int,
    conn: RequestConnection,
    access: Annotated[ProjectAccess, Depends(require_project_permission("files.delete"))],
) -> None:
    """Delete one file metadata row, then the stored file.

    Project managers and tenant admins delete any file; inspectors only the files they uploaded.
    """
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        row = get_file(conn, project_id, file_id)
    if row is None:
        raise HTTPException(status_code=404, detail="File not found.")
    access.require(
        conn, "files.delete", owner_id=row["uploaded_by"], resource=project_resource(project_id, f"file:{file_id}")
    )
    with tenant_tx(conn, access.tenant):
        if not conn.execute("DELETE FROM files WHERE id = %s AND project_id = %s", (file_id, project_id)).rowcount:
            raise HTTPException(status_code=404, detail="File not found.")
        record_event(
            conn,
            "files.delete",
            project_resource(project_id, f"file:{file_id}"),
            details={"filename": row["filename"], "uploaded_by": str(row["uploaded_by"]) if row["uploaded_by"] else None},
        )
    if row["storage_key"]:
        delete_file(access.tenant.tenant_id, str(row["storage_key"]))
    elif row["file_path"]:  # stored before tenant-scoped storage (not relocated yet)
        delete_legacy_file(project_id, str(row["file_path"]))
