"""Test helpers for carbon rows. Every value here is fake test data, not a real emission factor."""

from __future__ import annotations

from backend.db.database import Connection, create_carbon_report
from backend.db.emission_factors import save_carbon_result

TEST_DATASET = "Test dataset (fake values)"


def add_computed_carbon_row(
    conn: Connection,
    project_id: int,
    file_id: int | None,
    material: str,
    volume_m3: float,
    carbon_kgco2e: float,
) -> int:
    """A carbon row with quantities and a matched result (inside `tenant_tx`); returns its id."""
    report_id = create_carbon_report(conn, project_id, file_id, material, volume_m3)
    save_carbon_result(
        conn,
        report_id,
        {
            "status": "matched",
            "carbon_kgco2e": carbon_kgco2e,
            "factor_source": f"{TEST_DATASET} test",
            "dataset_name": TEST_DATASET,
            "dataset_version": "test",
            "licence_name": "test licence",
            "data_quality_tier": "generic",
            "lifecycle_modules": "A1-A3",
            "declared_unit": "m3",
            "factor_kgco2e_per_unit": carbon_kgco2e / volume_m3 if volume_m3 else None,
            "quantity_declared": volume_m3,
            "unit_conversion": "test",
        },
    )
    return report_id
