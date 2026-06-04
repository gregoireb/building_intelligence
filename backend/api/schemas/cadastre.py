"""Pydantic schemas for project cadastre enrichment."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class CadastreCoordinates(BaseModel):
    """Normalized latitude/longitude pair for UI display."""

    lat: float | None = None
    lon: float | None = None


class CadastreGeometry(BaseModel):
    """GeoJSON-compatible parcel geometry."""

    type: str
    coordinates: list[Any]


class CadastreSummary(BaseModel):
    """Cadastre enrichment summary exposed on the project detail page."""

    project_id: int
    status: str = Field(
        description="Cadastre enrichment status: available, pending, failed, unavailable, or not_requested.",
    )
    source: str = Field(default="Geoportail Luxembourg")
    normalized_address: str | None = None
    cadastral_reference: str | None = None
    surface_m2: float | None = None
    coordinates: CadastreCoordinates | None = None
    parcel_label: str | None = None
    parcel_objectid: int | None = None
    parcel_nature_code: int | None = None
    has_parcel_geometry: bool = False
    parcel_geometry: CadastreGeometry | None = None
    last_updated: str | None = None
    error_message: str | None = None
