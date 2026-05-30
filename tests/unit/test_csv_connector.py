"""Unit tests for generic and GHSL-specific CSV connectors."""

from __future__ import annotations

from pathlib import Path

from backend.pipeline.connectors.csv_connector import CSVConnector, GHSLConnector


def test_csv_connector_renames_and_coerces_values(tmp_path: Path) -> None:
    """Generic CSV connector should rename columns and coerce numeric values."""
    csv_path = tmp_path / "generic.csv"
    csv_path.write_text("ID,VALUE,TEXT\n1,12.5,hello\n", encoding="utf-8")

    connector = CSVConnector(
        csv_path,
        column_map={"ID": "id", "VALUE": "value"},
        required_columns={"id", "value"},
    )
    result = connector.run()

    assert result.status == "success"
    assert result.chunks

    metadata = result.chunks[0].metadata["record"]
    assert metadata["id"] == 1
    assert isinstance(metadata["id"], int)
    assert metadata["value"] == 12.5
    assert isinstance(metadata["value"], float)
    assert metadata["TEXT"] == "hello"


def test_ghsl_connector_builds_natural_chunk_and_validates_required_columns(tmp_path: Path) -> None:
    """GHSL connector should map columns and fail validation when required data is missing."""
    csv_path = tmp_path / "ghsl.csv"
    csv_path.write_text(
        (
            "GID,YEAR_BUILT,FLOOR_AREA,HEIGHT,USE_TYPE,COUNTRY,LATITUDE,LONGITUDE\n"
            "A-1,1998,250.5,15.2,residential,BE,50.84,4.35\n"
            "A-2,,300.0,18.1,office,BE,50.85,4.36\n"
        ),
        encoding="utf-8",
    )

    result = GHSLConnector(csv_path).run()

    assert result.status == "partial"
    assert result.chunks
    assert any("year_built" in error for error in result.validation.errors)

    first_text = result.chunks[0].text
    assert "Building A-1 in BE is a residential asset" in first_text
    assert "floor area 250.5 m2" in first_text
