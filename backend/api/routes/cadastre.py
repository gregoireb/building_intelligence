"""Cadastre summary API routes."""

from __future__ import annotations

import html
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response

from backend.api.authorization import ProjectAccess, require_project_permission
from backend.api.dependencies import RequestConnection
from backend.api.schemas import CadastreCoordinates, CadastreGeometry, CadastreSummary
from backend.db.database import Connection, get_project, iso_timestamp, json_value
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/projects/{project_id}/cadastre", tags=["cadastre"])
CadastreRead = Annotated[ProjectAccess, Depends(require_project_permission("cadastre.read"))]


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


def _is_lon_lat_pair(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) >= 2
        and isinstance(value[0], (int, float))
        and isinstance(value[1], (int, float))
    )


def _extract_geometry(value: Any) -> CadastreGeometry | None:
    if not isinstance(value, list) or not value:
        return None

    first = value[0]
    if (
        isinstance(first, list)
        and first
        and isinstance(first[0], list)
        and first[0]
        and _is_lon_lat_pair(first[0])
    ):
        return CadastreGeometry(type="Polygon", coordinates=value)

    if (
        isinstance(first, list)
        and first
        and isinstance(first[0], list)
        and first[0]
        and isinstance(first[0][0], list)
        and first[0][0]
        and _is_lon_lat_pair(first[0][0])
    ):
        return CadastreGeometry(type="MultiPolygon", coordinates=value)

    return None


def _load_latest_api_metadata(conn: Connection, project_id: int) -> tuple[dict[str, Any] | None, str | None]:
    chunk_row = conn.execute(
        """
        SELECT metadata, created_at
        FROM chunks
        WHERE project_id = %s AND source_type = 'api' AND file_id IS NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    if chunk_row is None:
        return None, None

    metadata = json_value(chunk_row["metadata"], {})
    if not isinstance(metadata, dict):
        metadata = {}
    created_at = iso_timestamp(chunk_row["created_at"]) or None
    return metadata, created_at


def _status_from_run(project: dict[str, Any], run_row: Any) -> tuple[str, str | None, str | None]:
    if run_row is None:
        if project.get("address"):
            return "not_requested", None, None
        return "not_requested", None, None

    run_status = str(run_row["status"]).strip().lower()
    last_updated = iso_timestamp(run_row["run_at"]) or None
    error_message = _safe_str(run_row["error_msg"])

    if run_status == "success":
        return "unavailable", last_updated, error_message
    if run_status in {"pending", "running"}:
        return "pending", last_updated, error_message
    if run_status == "failed":
        return "failed", last_updated, error_message
    return run_status or "unavailable", last_updated, error_message


def _ring_to_kml_coordinates(ring: list[Any]) -> str:
    values: list[str] = []
    for point in ring:
        if _is_lon_lat_pair(point):
            values.append(f"{float(point[0])},{float(point[1])},0")
    return " ".join(values)


def _polygon_to_kml(polygon: list[Any]) -> str:
    if not polygon:
        return ""

    outer_ring = polygon[0] if isinstance(polygon[0], list) else []
    outer_coordinates = _ring_to_kml_coordinates(outer_ring)
    inner_sections: list[str] = []
    for ring in polygon[1:]:
        if isinstance(ring, list):
            inner_coordinates = _ring_to_kml_coordinates(ring)
            if inner_coordinates:
                inner_sections.append(
                    "<innerBoundaryIs><LinearRing><coordinates>"
                    f"{inner_coordinates}"
                    "</coordinates></LinearRing></innerBoundaryIs>"
                )
    if not outer_coordinates:
        return ""
    return (
        "<Polygon><outerBoundaryIs><LinearRing><coordinates>"
        f"{outer_coordinates}"
        "</coordinates></LinearRing></outerBoundaryIs>"
        f"{''.join(inner_sections)}"
        "</Polygon>"
    )


def _geometry_to_kml(geometry: CadastreGeometry) -> str:
    if geometry.type == "Polygon":
        return _polygon_to_kml(geometry.coordinates)

    if geometry.type == "MultiPolygon":
        polygons = [segment for segment in geometry.coordinates if isinstance(segment, list)]
        polygon_sections = [section for section in (_polygon_to_kml(polygon) for polygon in polygons) if section]
        if not polygon_sections:
            return ""
        return f"<MultiGeometry>{''.join(polygon_sections)}</MultiGeometry>"

    return ""


def _build_kml_document(project: dict[str, Any], metadata: dict[str, Any], geometry: CadastreGeometry) -> str:
    raw_project_name = str(project.get("name") or f"Project {project['id']}")
    raw_cadastre_name = str(metadata.get("cadastral_reference") or raw_project_name)
    raw_normalized_address = str(metadata.get("address") or project.get("address") or "Unknown address")
    project_name = html.escape(raw_project_name)
    cadastre_name = html.escape(raw_cadastre_name)
    surface_value = metadata.get("surface_m2")
    surface_text = f"{float(surface_value):.2f} m2" if isinstance(surface_value, (int, float)) else "Unknown"
    polygon_markup = _geometry_to_kml(geometry)
    if not polygon_markup:
        msg = "Parcel geometry is not available for KML export."
        raise HTTPException(status_code=404, detail=msg)

    description = html.escape(
        f"Address: {raw_normalized_address}; Cadastre: {metadata.get('cadastral_reference') or 'unknown'}; "
        f"Surface: {surface_text}"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<kml xmlns="http://www.opengis.net/kml/2.2">'
        "<Document>"
        f"<name>{project_name}</name>"
        "<Placemark>"
        f"<name>{cadastre_name}</name>"
        f"<description>{description}</description>"
        "<Style>"
        "<LineStyle><color>ff0f5bd3</color><width>2</width></LineStyle>"
        "<PolyStyle><color>660f5bd3</color></PolyStyle>"
        "</Style>"
        f"{polygon_markup}"
        "</Placemark>"
        "</Document>"
        "</kml>"
    )


def _load_cadastre_state(
    conn: Connection, project_id: int
) -> tuple[dict[str, Any], dict[str, Any] | None, str | None, Any]:
    """Read the project, its latest Geoportail metadata and, without metadata, its latest run."""
    project = get_project(conn, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    metadata, created_at = _load_latest_api_metadata(conn, project_id)
    run_row = None
    if metadata is None:
        run_row = conn.execute(
            """
            SELECT status, error_msg, run_at
            FROM pipeline_runs
            WHERE project_id = %s AND file_id IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    return project, metadata, created_at, run_row


@router.get("", response_model=CadastreSummary)
def get_project_cadastre(conn: RequestConnection, access: CadastreRead) -> CadastreSummary:
    """Return the latest Geoportail-derived cadastre summary for one project."""
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        project, metadata, created_at, run_row = _load_cadastre_state(conn, project_id)

    if metadata is not None:
        geometry = _extract_geometry(metadata.get("parcel_geometry"))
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
            has_parcel_geometry=geometry is not None,
            parcel_geometry=geometry,
            last_updated=created_at,
            error_message=None,
        )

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


@router.get("/kml")
def download_project_cadastre_kml(conn: RequestConnection, access: CadastreRead) -> Response:
    """Return the latest parcel geometry as a Google Earth KML document."""
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        project, metadata, _created_at, _run = _load_cadastre_state(conn, project_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="No cadastre enrichment found for this project.")

    geometry = _extract_geometry(metadata.get("parcel_geometry"))
    if geometry is None:
        raise HTTPException(status_code=404, detail="No parcel geometry found for this project.")

    kml = _build_kml_document(project=project, metadata=metadata, geometry=geometry)
    cadastral_reference = _safe_str(metadata.get("cadastral_reference")) or f"project-{project_id}"
    headers = {"Content-Disposition": f'attachment; filename="{cadastral_reference}.kml"'}
    return Response(content=kml, media_type="application/vnd.google-earth.kml+xml", headers=headers)
