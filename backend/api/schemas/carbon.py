"""Pydantic schemas for embodied carbon reporting and the emission-factor library."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator

CARBON_DISCLAIMER = (
    "Embodied carbon values are indicative estimates (A1-A3, ESRS E1-6) computed from model quantities "
    "and the emission factors your organization imported; they are not a compliance-grade LCA and are "
    "not certifiable without product-specific EPDs."
)
NO_DATASET_DISCLAIMER = (
    "No emission factor was applied: import an emission-factor dataset your organization is licensed "
    "to use (Administration > Emission factors), then recalculate."
)

CarbonStatus = Literal["pending", "matched", "no_factor", "no_quantity"]
DatasetStatus = Literal["draft", "active", "retired"]
DeclaredUnit = Literal["kg", "t", "m3", "m2", "m", "piece"]
DataQualityTier = Literal["epd_specific", "generic", "default"]


class CarbonRow(BaseModel):
    """One IFC element of a project carbon summary: quantities, result and factor provenance."""

    id: int | None = None
    file_id: int | None = None
    element_guid: str | None = None
    ifc_type: str | None = None
    material: str
    volume_m3: float | None = None
    status: CarbonStatus = "matched"
    carbon_kgco2e: float | None = Field(default=None, description="A1-A3 kgCO2e; null when no factor applied.")
    factor_source: str | None = Field(default=None, description="Dataset name and version of the factor used.")
    factor_id: int | None = None
    dataset_name: str | None = None
    dataset_version: str | None = None
    licence_name: str | None = None
    data_quality_tier: DataQualityTier | None = None
    lifecycle_modules: str | None = None
    declared_unit: DeclaredUnit | None = None
    factor_kgco2e_per_unit: float | None = None
    quantity_declared: float | None = None
    unit_conversion: str | None = None
    module_d_kgco2e: float | None = Field(default=None, description="Module D, never included in A1-A3 totals.")
    calculation_note: str | None = None
    calculated_at: str | None = None


class CarbonDatasetUsed(BaseModel):
    """A dataset at least one row of the summary was computed with."""

    dataset_name: str
    dataset_version: str
    licence_name: str | None = None
    rows: int


class CarbonSummary(BaseModel):
    """Aggregated embodied carbon response for one project."""

    project_id: int
    total_kgco2e: float = Field(description="A1-A3 total of the rows with a factor.")
    total_module_d_kgco2e: float | None = Field(default=None, description="Module D, reported separately.")
    matched_count: int = 0
    unmatched_count: int = 0
    unmatched_materials: list[str] = Field(default_factory=list)
    datasets_used: list[CarbonDatasetUsed] = Field(default_factory=list)
    rows: list[CarbonRow]
    disclaimer: str = CARBON_DISCLAIMER


class CarbonRecalculation(BaseModel):
    """Rows recomputed per status."""

    matched: int
    no_factor: int
    no_quantity: int
    projects: int = 1


# --------------------------------------------------------------------------- factor library


class _DatasetFields(BaseModel):
    publisher: str | None = Field(default=None, max_length=200)
    licence_uri: HttpUrl | None = None
    source_uri: HttpUrl | None = None
    valid_from: date | None = None
    valid_until: date | None = None
    notes: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def _validity(self) -> _DatasetFields:
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            raise ValueError("valid_until must not be before valid_from.")
        return self


class EmissionFactorDatasetCreate(_DatasetFields):
    name: str = Field(min_length=1, max_length=200)
    dataset_version: str = Field(min_length=1, max_length=100)
    licence_name: str = Field(min_length=1, max_length=200)
    commercial_use_allowed: bool = Field(
        description="Whether the licence allows use in a commercial product. False: never used for calculations."
    )
    status: DatasetStatus = "active"


class EmissionFactorDatasetUpdate(_DatasetFields):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    dataset_version: str | None = Field(default=None, min_length=1, max_length=100)
    licence_name: str | None = Field(default=None, min_length=1, max_length=200)
    commercial_use_allowed: bool | None = None
    status: DatasetStatus | None = None


class EmissionFactorDatasetResponse(BaseModel):
    id: int
    name: str
    publisher: str | None = None
    dataset_version: str
    licence_name: str
    licence_uri: str | None = None
    source_uri: str | None = None
    commercial_use_allowed: bool
    valid_from: date | None = None
    valid_until: date | None = None
    notes: str | None = None
    status: DatasetStatus
    usable: bool = Field(description="Active, valid today and licensed for commercial use: used for calculations.")
    factor_count: int
    created_by: str | None = None
    created_at: str
    updated_at: str


class EmissionFactorResponse(BaseModel):
    id: int
    dataset_id: int
    material_key: str
    category: str | None = None
    aliases: list[str] = Field(default_factory=list)
    declared_unit: DeclaredUnit
    kgco2e_per_unit: float
    lifecycle_modules: str
    module_d_kgco2e_per_unit: float | None = None
    data_quality_tier: DataQualityTier
    density_kg_m3: float | None = None
    epd_reference: str | None = None
    source_uri: str | None = None


class EmissionFactorImportResult(BaseModel):
    dataset_id: int
    imported: int
    replaced: bool
    factor_count: int
