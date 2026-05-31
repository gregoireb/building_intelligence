"""Pydantic schemas for embodied carbon reporting responses."""

from __future__ import annotations

from pydantic import BaseModel, Field

CARBON_DISCLAIMER = (
    "Embodied carbon values are indicative estimates based on generic factors and model data quality; "
    "they are not a compliance-grade LCA."
)


class CarbonRow(BaseModel):
    """One material line item in a project carbon summary."""

    material: str
    volume_m3: float
    carbon_kgco2e: float
    factor_source: str = Field(
        description="Name of the emissions factor dataset or methodology used for this row."
    )


class CarbonSummary(BaseModel):
    """Aggregated embodied carbon response for one project."""

    project_id: int
    total_kgco2e: float
    rows: list[CarbonRow]
    disclaimer: str = CARBON_DISCLAIMER
