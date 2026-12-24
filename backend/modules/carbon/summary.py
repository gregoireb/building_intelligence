"""Project carbon summary: rows with factor provenance, totals, unmatched materials, datasets used."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from backend.api.schemas.carbon import (
    CARBON_DISCLAIMER,
    NO_DATASET_DISCLAIMER,
    CarbonDatasetUsed,
    CarbonRow,
    CarbonSummary,
)
from backend.db.database import iso_timestamp
from backend.modules.carbon.calculation import STATUS_MATCHED


def _row(item: dict[str, Any]) -> CarbonRow:
    def number(key: str) -> float | None:
        value = item.get(key)
        return None if value is None else float(value)

    return CarbonRow(
        id=int(item["id"]),
        file_id=item.get("file_id"),
        element_guid=item.get("element_guid"),
        ifc_type=item.get("ifc_type"),
        material=str(item["material"]),
        volume_m3=number("volume_m3"),
        status=item.get("status") or "pending",
        carbon_kgco2e=number("carbon_kgco2e"),
        factor_source=item.get("factor_source"),
        factor_id=item.get("factor_id"),
        dataset_name=item.get("dataset_name"),
        dataset_version=item.get("dataset_version"),
        licence_name=item.get("licence_name"),
        data_quality_tier=item.get("data_quality_tier"),
        lifecycle_modules=item.get("lifecycle_modules"),
        declared_unit=item.get("declared_unit"),
        factor_kgco2e_per_unit=number("factor_kgco2e_per_unit"),
        quantity_declared=number("quantity_declared"),
        unit_conversion=item.get("unit_conversion"),
        module_d_kgco2e=number("module_d_kgco2e"),
        calculation_note=item.get("calculation_note"),
        calculated_at=iso_timestamp(item["calculated_at"]) if item.get("calculated_at") else None,
    )


def disclaimer_for(datasets: Sequence[CarbonDatasetUsed]) -> str:
    """The transparency note naming the datasets actually used (or saying none was)."""
    if not datasets:
        return NO_DATASET_DISCLAIMER
    names = "; ".join(
        f"{d.dataset_name} {d.dataset_version}" + (f" (licence: {d.licence_name})" if d.licence_name else "")
        for d in datasets
    )
    return f"Emission factors from: {names}. {CARBON_DISCLAIMER}"


def build_summary(project_id: int, rows: Sequence[dict[str, Any]]) -> CarbonSummary:
    report_rows = [_row(item) for item in rows]
    matched = [row for row in report_rows if row.status == STATUS_MATCHED and row.carbon_kgco2e is not None]
    unmatched = [row for row in report_rows if row.status != STATUS_MATCHED]
    datasets: dict[tuple[str, str, str | None], int] = {}
    for row in matched:
        key = (row.dataset_name or "unknown dataset", row.dataset_version or "", row.licence_name)
        datasets[key] = datasets.get(key, 0) + 1
    used = [
        CarbonDatasetUsed(dataset_name=name, dataset_version=version, licence_name=licence, rows=count)
        for (name, version, licence), count in sorted(datasets.items(), key=lambda item: (item[0][0].lower(), item[0][1]))
    ]
    module_d = [row.module_d_kgco2e for row in matched if row.module_d_kgco2e is not None]
    return CarbonSummary(
        project_id=project_id,
        total_kgco2e=sum(row.carbon_kgco2e or 0.0 for row in matched),
        total_module_d_kgco2e=sum(module_d) if module_d else None,
        matched_count=len(matched),
        unmatched_count=len(unmatched),
        unmatched_materials=sorted({row.material for row in unmatched}, key=str.lower),
        datasets_used=used,
        rows=report_rows,
        disclaimer=disclaimer_for(used),
    )
