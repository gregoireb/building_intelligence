"""Carbon API routes: project summary and recalculation (module `carbon`).

    GET  /api/v1/projects/{project_id}/carbon               (`carbon.read`)
    POST /api/v1/projects/{project_id}/carbon/recalculate   (`carbon.recompute`)

Carbon is computed from the quantities stored per IFC element and the tenant's emission-factor
library (`backend.modules.carbon.calculation`); a recalculation never re-parses the model.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from backend.api.authorization import ProjectAccess, require_project_permission
from backend.api.dependencies import RequestConnection
from backend.api.schemas.carbon import CarbonSummary
from backend.db.audit import record_event
from backend.db.database import list_carbon_reports
from backend.db.tenancy import tenant_tx

router = APIRouter(prefix="/api/v1/projects/{project_id}/carbon", tags=["carbon"])


# The calculation lives in the carbon module package, whose manifest imports this router:
# imported inside the handlers to avoid an import cycle.


@router.get("", response_model=CarbonSummary)
def get_project_carbon(
    conn: RequestConnection, access: Annotated[ProjectAccess, Depends(require_project_permission("carbon.read"))]
) -> CarbonSummary:
    """Embodied carbon (A1-A3) per IFC element with the factor, dataset and licence used."""
    from backend.modules.carbon.summary import build_summary

    project_id = access.project_id
    with tenant_tx(conn, access.tenant, read_only=True):
        rows = list_carbon_reports(conn, project_id=project_id)
    return build_summary(project_id, rows)


@router.post("/recalculate", response_model=CarbonSummary)
def recalculate_project_carbon(
    conn: RequestConnection, access: Annotated[ProjectAccess, Depends(require_project_permission("carbon.recompute"))]
) -> CarbonSummary:
    """Recompute every carbon row of the project with the factors usable today (e.g. after an import)."""
    from backend.modules.carbon.calculation import recalculate
    from backend.modules.carbon.summary import build_summary

    project_id = access.project_id
    with tenant_tx(conn, access.tenant):
        counts = recalculate(conn, project_id=project_id)
        record_event(conn, "carbon.recompute", f"project:{project_id}", details=counts)
        rows = list_carbon_reports(conn, project_id=project_id)
    return build_summary(project_id, rows)
