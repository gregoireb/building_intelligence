"""File upload/list/status/delete API routes."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile, status

from backend.api.dependencies import upload_rate_limit
from backend.api.schemas import FileResponse, PipelineStatus
from backend.core.config import settings
from backend.core.storage import UploadRejectedError, save_upload
from backend.core.storage import delete_file as delete_file_from_disk
from backend.db.database import (
    create_file,
    get_db_connection,
    get_project,
    iso_timestamp,
    list_files,
    list_pipeline_runs,
)
from backend.pipeline.orchestrator import ingest_file

router = APIRouter(prefix="/api/v1/projects/{project_id}/files", tags=["files"])


def _to_file_response(row: dict) -> FileResponse:
    return FileResponse(
        id=int(row["id"]),
        project_id=int(row["project_id"]),
        filename=str(row["filename"]),
        file_type=str(row["file_type"]),
        status=str(row["status"]),
        created_at=iso_timestamp(row["created_at"]),
    )


async def _run_ingestion_task(project_id: int, file_id: int, file_path: str) -> None:
    conn = get_db_connection()
    try:
        await ingest_file(project_id=project_id, file_id=file_id, file_path=Path(file_path), conn=conn)
    finally:
        conn.close()


@router.post(
    "",
    response_model=FileResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(upload_rate_limit)],
)
async def upload_file(
    project_id: int,
    background_tasks: BackgroundTasks,
    uploaded_file: UploadFile = File(...),
) -> FileResponse:
    """Upload one PDF/IFC file and trigger async ingestion pipeline for that file.

    The name is sanitized (and de-duplicated), the size capped by MAX_UPLOAD_SIZE_MB, the
    extension checked against ALLOWED_UPLOAD_EXTENSIONS and the content against its magic bytes.
    """
    conn = get_db_connection()
    try:
        project = get_project(conn, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")

        try:
            file_path, _detected = await save_upload(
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

        try:
            file_id = create_file(
                connection=conn,
                project_id=project_id,
                filename=file_path.name,
                file_type=file_path.suffix.lower().lstrip(".") or "unknown",
                file_path=str(file_path),
                status="pending",
            )
        except Exception:
            file_path.unlink(missing_ok=True)
            raise
        created_row = conn.execute(
            """
            SELECT id, project_id, filename, file_type, status, created_at
            FROM files
            WHERE id = %s
            """,
            (file_id,),
        ).fetchone()
        if created_row is None:
            raise HTTPException(status_code=500, detail="File created but cannot be loaded.")

        background_tasks.add_task(
            _run_ingestion_task,
            project_id,
            file_id,
            str(file_path),
        )
        return _to_file_response(dict(created_row))
    finally:
        conn.close()


@router.get("", response_model=list[FileResponse])
def get_project_files(project_id: int) -> list[FileResponse]:
    """List all files linked to one project."""
    conn = get_db_connection()
    try:
        project = get_project(conn, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        return [_to_file_response(row) for row in list_files(conn, project_id)]
    finally:
        conn.close()


@router.get("/{file_id}/status", response_model=PipelineStatus)
def get_pipeline_status(project_id: int, file_id: int) -> PipelineStatus:
    """Return latest pipeline status for one project file."""
    conn = get_db_connection()
    try:
        file_row = conn.execute(
            "SELECT id FROM files WHERE id = %s AND project_id = %s",
            (file_id, project_id),
        ).fetchone()
        if file_row is None:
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
    finally:
        conn.close()


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_file(project_id: int, file_id: int) -> None:
    """Delete one file metadata row and remove file from disk."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT id, filename
            FROM files
            WHERE id = %s AND project_id = %s
            """,
            (file_id, project_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="File not found.")
        filename = str(row["filename"])
        delete_file_from_disk(project_id=project_id, filename=filename)
        conn.execute("DELETE FROM files WHERE id = %s", (file_id,))
    finally:
        conn.close()
