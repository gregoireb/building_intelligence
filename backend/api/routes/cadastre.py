"""Cadastre summary API routes."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException

from backend.api.schemas import CadastreCoordinates, CadastreSummary
from backend.db.database import get_db_connection, get_project

router = APIRouter(prefix="/api/v1/projects/{project_id}/cadastre", tags=["cadastre"])


def _safe_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate or None


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _extract_coordinates(value: Any) -> CadastreCoordinates | None:
    if (
        isinstance(value, (list, tuple))
        and len(value) >= 2
        and isinstance(value[0], (int, float))
        and isinstance(value[1], (int, float))
    ):
        return CadastreCoordinates(lat=float(value[1]), lon=float(value[0]))
    return None


def _status_from_run(project: dict[str, Any], run_row: Any) -> tuple[str, str | None, str | None]:
    if run_row is None:
        if project.get("address"):
            return "not_requested", None, None
        return "not_requested", None, None

    run_status = str(run_row["status"]).strip().lower()
    last_updated = str(run_row["run_at"]) if run_row["run_at"] is not None else None
    error_message = _safe_str(run_row["error_msg"])

    if run_status == "success":
        return "unavailable", last_updated, error_message
    if run_status in {"pending", "running"}:
        return "pending", last_updated, error_message
    if run_status == "failed":
        return "failed", last_updated, error_message
    return run_status or "unavailable", last_updated, error_message


@router.get("", response_model=CadastreSummary)
def get_project_cadastre(project_id: int) -> CadastreSummary:
    """Return the latest Geoportail-derived cadastre summary for one project."""
    conn = get_db_connection()
    try:
        project = get_project(conn, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")

        chunk_row = conn.execute(
            """
            SELECT metadata, created_at
            FROM chunks
            WHERE project_id = ? AND source_type = 'api' AND file_id IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()

        if chunk_row is not None:
            try:
                metadata = json.loads(str(chunk_row["metadata"]))
            except json.JSONDecodeError:
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}

            return CadastreSummary(
                project_id=project_id,
                status="available",
                normalized_address=_safe_str(metadata.get("address")),
                cadastral_reference=_safe_str(metadata.get("cadastral_reference")),
                surface_m2=_safe_float(metadata.get("surface_m2")),
                coordinates=_extract_coordinates(metadata.get("coordinates")),
                parcel_label=_safe_str(metadata.get("parcel_label")),
                parcel_objectid=_safe_int(metadata.get("parcel_objectid")),
                parcel_nature_code=_safe_int(metadata.get("parcel_nature_code")),
                has_parcel_geometry=bool(metadata.get("parcel_geometry")),
                last_updated=str(chunk_row["created_at"]) if chunk_row["created_at"] is not None else None,
                error_message=None,
            )

        run_row = conn.execute(
            """
            SELECT status, error_msg, run_at
            FROM pipeline_runs
            WHERE project_id = ? AND file_id IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        status, last_updated, error_message = _status_from_run(project, run_row)
        return CadastreSummary(
            project_id=project_id,
            status=status,
            normalized_address=None,
            cadastral_reference=None,
            surface_m2=None,
            coordinates=None,
            parcel_label=None,
            parcel_objectid=None,
            parcel_nature_code=None,
            has_parcel_geometry=False,
            last_updated=last_updated,
            error_message=error_message,
        )
    finally:
        conn.close()
