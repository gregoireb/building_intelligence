"""Carbon summary API routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from backend.api.authorization import ProjectAccess, require_project_permission
from backend.api.dependencies import RequestConnection
from backend.api.schemas import CARBON_DISCLAIMER, CarbonRow, CarbonSummary
from backend.db.database import list_carbon_reports
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/projects/{project_id}/carbon", tags=["carbon"])


@router.get("", response_model=CarbonSummary)
def get_project_carbon(
    conn: RequestConnection, access: Annotated[ProjectAccess, Depends(require_project_permission("carbon.read"))]
) -> CarbonSummary:
    """Return CSRD-style embodied carbon summary for one project."""
    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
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
