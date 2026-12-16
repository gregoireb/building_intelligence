"""Carbon summary API routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from backend.api.dependencies import RequestConnection, TenantDep
from backend.api.schemas import CARBON_DISCLAIMER, CarbonRow, CarbonSummary
from backend.db.database import get_project, list_carbon_reports
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/projects/{project_id}/carbon", tags=["carbon"])


@router.get("", response_model=CarbonSummary)
def get_project_carbon(project_id: int, conn: RequestConnection, tenant: TenantDep) -> CarbonSummary:
    """Return CSRD-style embodied carbon summary for one project."""
    with tenant_tx(conn, tenant):
        if get_project(conn, project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        rows = list_carbon_reports(conn, project_id=project_id)
    report_rows = [
        CarbonRow(
            material=str(item["material"]),
            volume_m3=float(item["volume_m3"]),
            carbon_kgco2e=float(item["carbon_kgco2e"]),
            factor_source=str(item["factor_source"]),
        )
        for item in rows
    ]
    total = sum(item.carbon_kgco2e for item in report_rows)
    return CarbonSummary(
        project_id=project_id,
        total_kgco2e=total,
        rows=report_rows,
        disclaimer=CARBON_DISCLAIMER,
    )
