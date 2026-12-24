"""Carbon hooks: one carbon report row per IFC element, computed from the tenant's factor library."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from backend.core.types import SourceType
from backend.db.database import Connection, create_carbon_report
from backend.modules.base import ChunksPersistedEvent
from backend.modules.carbon.calculation import recalculate
from backend.pipeline.connectors.base import Chunk


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def insert_carbon_reports(
    conn: Connection, chunks: Sequence[Chunk], project_id: int, file_id: int | None
) -> int:
    """Store the quantities of every IFC element chunk, then compute their carbon (same transaction).

    The quantities are kept on the row so carbon can be recalculated after a factor import
    without parsing the model again. Returns the number of rows inserted.
    """
    report_ids: list[int] = []
    for chunk in chunks:
        metadata = chunk.metadata
        if not metadata.get("ifc_type"):
            continue
        materials = metadata.get("materials")
        material = str(materials[0]) if isinstance(materials, list) and materials else "unknown"
        report_ids.append(
            create_carbon_report(
                connection=conn,
                project_id=project_id,
                file_id=file_id,
                material=material,
                volume_m3=_number(metadata.get("volume_m3")),
                element_guid=str(metadata["guid"]) if metadata.get("guid") else None,
                ifc_type=str(metadata["ifc_type"]),
                area_m2=_number(metadata.get("area_m2")),
                length_m=_number(metadata.get("length_m")),
                mass_kg=_number(metadata.get("mass_kg")),
                density_kg_m3=_number(metadata.get("density_kg_m3")),
            )
        )
    if report_ids:
        recalculate(conn, report_ids=report_ids)
    return len(report_ids)


def on_chunks_persisted(event: ChunksPersistedEvent) -> None:
    """After an IFC file's chunks are stored (same transaction), store and compute its carbon rows."""
    if event.source_type != SourceType.IFC or event.file_id is None:
        return
    insert_carbon_reports(event.conn, event.chunks, event.project_id, event.file_id)
