"""Cadastre module: Luxembourg Geoportail enrichment of project addresses (parcel, surface, KML)."""

from __future__ import annotations

from pathlib import Path

from backend.api.routes.cadastre import router as cadastre_router
from backend.core.types import SourceType
from backend.modules.base import ON_PROJECT_CREATED, ModuleSpec
from backend.modules.cadastre.hooks import on_project_created
from backend.pipeline.connectors.base import DataConnector
from backend.pipeline.connectors.geoportail_connector import GeoportailConnector


def geoportail_connector(
    *, file_path: Path | None = None, address: str | None = None
) -> DataConnector:
    if not address or not address.strip():
        raise ValueError("address is required for API ingestion.")
    return GeoportailConnector(address=address.strip())


MODULE = ModuleSpec(
    key="cadastre",
    name="Cadastre",
    version="1.0.0",
    description="Geoportail.lu parcel enrichment of project addresses (Luxembourg), cadastre tab and KML export.",
    default_enabled=True,
    depends_on=("core",),
    routers=(cadastre_router,),
    connectors={SourceType.API: geoportail_connector},
    hooks={ON_PROJECT_CREATED: on_project_created},
)
