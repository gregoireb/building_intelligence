"""Licensed corpora API (ticket #85, ADR 0001 "Licensed corpora", module `corpora`).

Tenant level (`corpora.manage`, tenant admins):

    POST/GET          /api/v1/corpora
    GET/PATCH/DELETE  /api/v1/corpora/{corpus_id}
    POST/GET          /api/v1/corpora/{corpus_id}/files
    DELETE            /api/v1/corpora/{corpus_id}/files/{corpus_file_id}

Project level:

    GET               /api/v1/projects/{project_id}/corpora               (`projects.read`)
    PUT/DELETE        /api/v1/projects/{project_id}/corpora/{corpus_id}   (`corpora.enable_for_project`)

A corpus belongs to the caller's tenant (row-level security): another tenant's corpus id answers
404 like a missing one. Writes are audited. Documents are stored under
`tenants/<tenant>/corpora/<corpus>/files/` and ingested in the background with the file pipeline.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile, status

from backend.api.authorization import AuthContext, ProjectAccess, project_resource, require_permission, require_project_permission
from backend.api.dependencies import RequestConnection, upload_rate_limit
from backend.api.schemas.corpus import (
    CorpusCreate,
    CorpusFileResponse,
    CorpusResponse,
    CorpusUpdate,
    ProjectCorpusResponse,
)
from backend.core.config import settings
from backend.core.storage import (
    UploadRejectedError,
    commit_upload,
    delete_file,
    discard_upload,
    save_corpus_upload,
)
from backend.core.storage import delete_corpus as delete_corpus_storage
from backend.db import corpora as db
from backend.db.audit import record_event
from backend.db.database import get_db_connection, iso_timestamp
from backend.db.tenancy import TenantContext, tenant_tx
from backend.pipeline.corpus_ingestion import ingest_corpus_file

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/corpora", tags=["corpora"])
project_router = APIRouter(prefix="/api/v1/projects/{project_id}/corpora", tags=["corpora"])

ManageCorpora = Annotated[AuthContext, Depends(require_permission("corpora.manage"))]
EnableForProject = Annotated[ProjectAccess, Depends(require_project_permission("corpora.enable_for_project"))]
ProjectRead = Annotated[ProjectAccess, Depends(require_project_permission("projects.read"))]

_NOT_FOUND = "Corpus not found."


def _optional_iso(value: Any) -> str | None:
    return iso_timestamp(value) or None


def _to_corpus(row: dict[str, Any]) -> CorpusResponse:
    return CorpusResponse(
        id=int(row["id"]),
        name=str(row["name"]),
        description=row.get("description"),
        licence_name=str(row["licence_name"]),
        licensor=row.get("licensor"),
        licence_expires_at=_optional_iso(row.get("licence_expires_at")),
        licence_notes=row.get("licence_notes"),
        licence_active=bool(row["licence_active"]),
        file_count=int(row.get("file_count") or 0),
        chunk_count=int(row.get("chunk_count") or 0),
        project_count=int(row.get("project_count") or 0),
        created_by=str(row["created_by"]) if row.get("created_by") else None,
        created_at=iso_timestamp(row["created_at"]),
        updated_at=iso_timestamp(row["updated_at"]),
    )


def _to_project_corpus(row: dict[str, Any]) -> ProjectCorpusResponse:
    return ProjectCorpusResponse(
        id=int(row["id"]),
        name=str(row["name"]),
        description=row.get("description"),
        licence_name=str(row["licence_name"]),
        licensor=row.get("licensor"),
        licence_expires_at=_optional_iso(row.get("licence_expires_at")),
        licence_active=bool(row["licence_active"]),
        enabled=bool(row["enabled"]),
        enabled_at=_optional_iso(row.get("enabled_at")),
    )


def _to_file(row: dict[str, Any]) -> CorpusFileResponse:
    return CorpusFileResponse(
        id=int(row["id"]),
        corpus_id=int(row["corpus_id"]),
        filename=str(row["filename"]),
        file_type=str(row["file_type"]),
        status=str(row["status"]),
        chunk_count=int(row.get("chunk_count") or 0),
        error_msg=row.get("error_msg"),
        sha256=row.get("sha256"),
        uploaded_by=str(row["uploaded_by"]) if row.get("uploaded_by") else None,
        created_at=iso_timestamp(row["created_at"]),
        processed_at=_optional_iso(row.get("processed_at")),
    )


def _corpus_or_404(conn: RequestConnection, corpus_id: int) -> dict[str, Any]:
    row = db.get_corpus(conn, corpus_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return row


def _duplicate_name() -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A corpus with this name already exists.")


# --------------------------------------------------------------------------- corpora


@router.post("", response_model=CorpusResponse, status_code=status.HTTP_201_CREATED)
def create_corpus(payload: CorpusCreate, conn: RequestConnection, auth: ManageCorpora) -> CorpusResponse:
    """Create a licensed corpus for the tenant. Documents are uploaded separately."""
    try:
        with tenant_tx(conn, auth.tenant):
            corpus_id = db.create_corpus(conn, payload.model_dump())
            record_event(conn, "corpora.manage", f"corpus:{corpus_id}", details={"op": "create", "name": payload.name})
            row = db.get_corpus(conn, corpus_id)
    except db.DuplicateCorpusNameError as exc:
        raise _duplicate_name() from exc
    return _to_corpus(row)


@router.get("", response_model=list[CorpusResponse])
def list_corpora(conn: RequestConnection, auth: ManageCorpora) -> list[CorpusResponse]:
    """Every corpus of the tenant with licence metadata and counts."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        return [_to_corpus(row) for row in db.list_corpora(conn)]


@router.get("/{corpus_id}", response_model=CorpusResponse)
def get_corpus(corpus_id: int, conn: RequestConnection, auth: ManageCorpora) -> CorpusResponse:
    with tenant_tx(conn, auth.tenant, read_only=True):
        return _to_corpus(_corpus_or_404(conn, corpus_id))


@router.patch("/{corpus_id}", response_model=CorpusResponse)
def update_corpus(corpus_id: int, payload: CorpusUpdate, conn: RequestConnection, auth: ManageCorpora) -> CorpusResponse:
    """Rename a corpus or update its licence (e.g. a renewed expiry date)."""
    changes = payload.model_dump(exclude_unset=True)
    for required in ("name", "licence_name"):
        if required in changes and changes[required] is None:
            raise HTTPException(status_code=422, detail=f"{required} cannot be null.")
    try:
        with tenant_tx(conn, auth.tenant):
            if not db.update_corpus(conn, corpus_id, changes):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
            record_event(
                conn,
                "corpora.manage",
                f"corpus:{corpus_id}",
                details={"op": "update", "fields": sorted(changes)},
            )
            row = db.get_corpus(conn, corpus_id)
    except db.DuplicateCorpusNameError as exc:
        raise _duplicate_name() from exc
    return _to_corpus(row)


@router.delete("/{corpus_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_corpus(corpus_id: int, conn: RequestConnection, auth: ManageCorpora) -> None:
    """Delete a corpus: its documents, chunks, vectors and project enablements, then stored files."""
    with tenant_tx(conn, auth.tenant):
        row = _corpus_or_404(conn, corpus_id)
        db.delete_corpus(conn, corpus_id)
        record_event(
            conn,
            "corpora.manage",
            f"corpus:{corpus_id}",
            details={"op": "delete", "name": row["name"], "files": int(row["file_count"])},
        )
    delete_corpus_storage(auth.tenant.tenant_id, corpus_id)


# --------------------------------------------------------------------------- documents


async def _run_corpus_ingestion_task(tenant: TenantContext, corpus_id: int, file_id: int, file_path: str) -> None:
    """Background job: ingest one corpus document. The tenant is passed explicitly at enqueue time."""
    conn = get_db_connection()
    try:
        await ingest_corpus_file(corpus_id=corpus_id, file_id=file_id, file_path=Path(file_path), conn=conn, tenant=tenant)
    except Exception:  # noqa: BLE001 - background job: log ids only, never document text
        logger.exception("Corpus ingestion failed: corpus=%s file=%s", corpus_id, file_id)
    finally:
        conn.close()


@router.post(
    "/{corpus_id}/files",
    response_model=CorpusFileResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(upload_rate_limit)],
)
async def upload_corpus_file(
    corpus_id: int,
    background_tasks: BackgroundTasks,
    conn: RequestConnection,
    auth: ManageCorpora,
    uploaded_file: UploadFile = File(...),
) -> CorpusFileResponse:
    """Upload one document (PDF by default, `CORPUS_UPLOAD_EXTENSIONS`) and ingest it in the background.

    Same checks as project uploads: sanitized name, size cap, extension allow-list, magic bytes.
    """
    tenant = auth.tenant
    with tenant_tx(conn, tenant, read_only=True):
        _corpus_or_404(conn, corpus_id)  # before streaming: nothing is written for a foreign id
    try:
        staged = await save_corpus_upload(
            tenant.tenant_id,
            corpus_id,
            uploaded_file.filename or "",
            uploaded_file.read,
            max_bytes=settings.max_upload_size_bytes,
            allowed_extensions=settings.CORPUS_UPLOAD_EXTENSIONS,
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
            file_id = db.allocate_corpus_file_id(conn)
            storage_key, file_path = commit_upload(staged, file_id)
            db.create_corpus_file(
                conn,
                file_id=file_id,
                corpus_id=corpus_id,
                filename=staged.filename,
                file_type=Path(staged.filename).suffix.lower().lstrip(".") or "unknown",
                storage_key=storage_key,
                sha256=staged.sha256,
            )
            row = db.get_corpus_file(conn, corpus_id, file_id)
            record_event(
                conn,
                "corpora.manage",
                f"corpus:{corpus_id}/file:{file_id}",
                details={"op": "upload", "filename": staged.filename},
            )
    except psycopg.errors.ForeignKeyViolation as exc:  # corpus deleted meanwhile
        discard_upload(staged, storage_key)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND) from exc
    except BaseException:
        discard_upload(staged, storage_key)
        raise

    background_tasks.add_task(_run_corpus_ingestion_task, tenant, corpus_id, file_id, str(file_path))
    return _to_file(row)


@router.get("/{corpus_id}/files", response_model=list[CorpusFileResponse])
def list_corpus_files(corpus_id: int, conn: RequestConnection, auth: ManageCorpora) -> list[CorpusFileResponse]:
    with tenant_tx(conn, auth.tenant, read_only=True):
        _corpus_or_404(conn, corpus_id)
        return [_to_file(row) for row in db.list_corpus_files(conn, corpus_id)]


@router.delete("/{corpus_id}/files/{corpus_file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_corpus_file(corpus_id: int, corpus_file_id: int, conn: RequestConnection, auth: ManageCorpora) -> None:
    """Delete one document of a corpus (its chunks and vectors cascade), then the stored file."""
    with tenant_tx(conn, auth.tenant):
        row = db.get_corpus_file(conn, corpus_id, corpus_file_id)
        if row is None or not db.delete_corpus_file(conn, corpus_id, corpus_file_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")
        record_event(
            conn,
            "corpora.manage",
            f"corpus:{corpus_id}/file:{corpus_file_id}",
            details={"op": "delete_file", "filename": row["filename"]},
        )
    delete_file(auth.tenant.tenant_id, str(row["storage_key"]))


# --------------------------------------------------------------------------- project enablement


@project_router.get("", response_model=list[ProjectCorpusResponse])
def list_project_corpora(conn: RequestConnection, access: ProjectRead) -> list[ProjectCorpusResponse]:
    """Corpora of the tenant as seen from the project.

    Callers who may enable corpora on the project see every corpus with its `enabled` flag;
    other project members see only the corpora enabled for the project.
    """
    can_enable = settings.AUTH_ENFORCEMENT == "off" or access.can("corpora.enable_for_project")
    with tenant_tx(conn, access.tenant, read_only=True):
        rows = db.list_project_corpora(conn, access.project_id)
    return [_to_project_corpus(row) for row in rows if can_enable or row["enabled"]]


def _set_enabled(conn: RequestConnection, access: ProjectAccess, corpus_id: int, enabled: bool) -> ProjectCorpusResponse:
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        if db.get_corpus(conn, corpus_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
        if enabled:
            changed = db.enable_corpus_for_project(conn, project_id, corpus_id)
        else:
            changed = db.disable_corpus_for_project(conn, project_id, corpus_id)
        if changed:
            record_event(
                conn,
                "corpora.enable_for_project",
                project_resource(project_id, f"corpus:{corpus_id}"),
                details={"enabled": enabled},
            )
        row = next(r for r in db.list_project_corpora(conn, project_id) if int(r["id"]) == corpus_id)
    return _to_project_corpus(row)


@project_router.put("/{corpus_id}", response_model=ProjectCorpusResponse)
def enable_project_corpus(corpus_id: int, conn: RequestConnection, access: EnableForProject) -> ProjectCorpusResponse:
    """Let the project's assistant retrieve from this corpus (idempotent)."""
    return _set_enabled(conn, access, corpus_id, True)


@project_router.delete("/{corpus_id}", response_model=ProjectCorpusResponse)
def disable_project_corpus(corpus_id: int, conn: RequestConnection, access: EnableForProject) -> ProjectCorpusResponse:
    """Stop retrieving from this corpus in the project (idempotent). The corpus itself is kept."""
    return _set_enabled(conn, access, corpus_id, False)
