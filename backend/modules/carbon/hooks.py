"""Carbon hooks: carbon report rows from IFC chunks (moved from the orchestrator, plan step 16)."""

from __future__ import annotations

from collections.abc import Sequence

from backend.core.types import SourceType
from backend.db.database import Connection, create_carbon_report
from backend.modules.base import ChunksPersistedEvent
from backend.pipeline.connectors.base import Chunk


def insert_carbon_reports(
    conn: Connection, chunks: Sequence[Chunk], project_id: int, file_id: int | None
) -> int:
    """One `carbon_reports` row per chunk carrying a `carbon_kgco2e` estimate."""
    inserted = 0
    for chunk in chunks:
        metadata = chunk.metadata
        carbon_value = metadata.get("carbon_kgco2e")
        if not isinstance(carbon_value, (int, float)):
            continue
        volume = metadata.get("volume_m3")
        volume_m3 = float(volume) if isinstance(volume, (int, float)) else 0.0
        materials = metadata.get("materials")
        material = "unknown"
        if isinstance(materials, list) and materials:
            material = str(materials[0])
        create_carbon_report(
            connection=conn,
            project_id=project_id,
            file_id=file_id,
            material=material,
            volume_m3=volume_m3,
            carbon_kgco2e=float(carbon_value),
            factor_source="generic_ifc_factor",
        )
        inserted += 1
    return inserted


def on_chunks_persisted(event: ChunksPersistedEvent) -> None:
    """After an IFC file's chunks are stored (same transaction), store its carbon estimates."""
    if event.source_type != SourceType.IFC or event.file_id is None:
        return
    insert_carbon_reports(event.conn, event.chunks, event.project_id, event.file_id)
