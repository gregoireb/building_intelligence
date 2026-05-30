"""CSV connectors for tabular source ingestion.

`CSVConnector` is intentionally generic:
- use `column_map` to rename incoming columns
- set `required_columns` to enforce schema constraints
- override `build_chunk_text` for source-specific narratives

Example `column_map`:
    {"YEAR_BUILT": "year_built", "FLOOR_AREA": "floor_area_m2"}

To support a new CSV source, subclass `CSVConnector`, define mapping/requirements,
and optionally customize `build_chunk_text`.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from backend.core.types import SourceType
from backend.pipeline.connectors.base import Chunk, ExtractionResult, FileConnector, ValidationReport


class CSVConnector(FileConnector):
    """Generic CSV connector with column mapping, validation, and numeric coercion."""

    source_type = SourceType.CSV

    def __init__(
        self,
        file_path: str | Path,
        column_map: dict[str, str] | None = None,
        required_columns: set[str] | None = None,
        delimiter: str = ",",
        max_rows: int | None = None,
    ) -> None:
        super().__init__(file_path=file_path)
        self.column_map = column_map or {}
        self.required_columns = required_columns or set()
        self.delimiter = delimiter
        self.max_rows = max_rows

    def extract(self) -> dict[str, Any]:
        """Read CSV rows, normalize column names, and coerce scalar values."""
        self._assert_exists()
        records: list[dict[str, Any]] = []

        with self.file_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, delimiter=self.delimiter)
            for row_index, row in enumerate(reader):
                if self.max_rows is not None and row_index >= self.max_rows:
                    break
                normalized = self._normalize_row(row)
                normalized["_row_index"] = row_index
                records.append(normalized)

        return {"records": records}

    def validate(self, raw: dict[str, Any]) -> ValidationReport:
        """Validate required columns and empty dataset conditions."""
        records = raw.get("records", [])
        if not records:
            return ValidationReport(
                is_valid=False,
                errors=["No CSV records were extracted."],
                warnings=[],
                stats={"rows": 0},
            )

        errors: list[str] = []
        missing_counts: dict[str, int] = {column: 0 for column in self.required_columns}
        for record in records:
            for column in self.required_columns:
                value = record.get(column)
                if value is None or (isinstance(value, str) and not value.strip()):
                    missing_counts[column] += 1

        for column, count in sorted(missing_counts.items()):
            if count > 0:
                errors.append(f"Required column '{column}' missing/empty in {count} row(s).")

        return ValidationReport(
            is_valid=not errors,
            errors=errors,
            warnings=[],
            stats={"rows": len(records)},
        )

    def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
        """Convert each normalized row into a textual chunk."""
        chunks: list[Chunk] = []
        for record in raw.get("records", []):
            row_index = int(record.get("_row_index", 0))
            chunk_record = {key: value for key, value in record.items() if key != "_row_index"}
            text = self.build_chunk_text(chunk_record)
            chunks.append(
                Chunk(
                    text=text,
                    source_type=self.source_type,
                    source_id=f"{self.source_id}#row:{row_index}",
                    metadata={"row_index": row_index, "record": chunk_record},
                )
            )
        return chunks

    def run(self) -> ExtractionResult:
        """Run connector lifecycle via base orchestration."""
        return super().run()

    def build_chunk_text(self, row: dict[str, Any]) -> str:
        """Build a default textual representation from one CSV row."""
        parts = [f"{key}={value}" for key, value in row.items()]
        return "; ".join(parts)

    def _normalize_row(self, row: dict[str, str | None]) -> dict[str, Any]:
        """Rename columns and coerce scalar values."""
        normalized: dict[str, Any] = {}
        for key, value in row.items():
            source_key = str(key).strip() if key is not None else ""
            target_key = self.column_map.get(source_key, source_key)
            normalized[target_key] = self._coerce_value(value)
        return normalized

    @staticmethod
    def _coerce_value(value: str | None) -> Any:
        """Convert string values to int/float when possible."""
        if value is None:
            return None
        text = value.strip()
        if text == "":
            return ""
        lowered = text.lower()
        if lowered in {"nan", "none", "null"}:
            return None
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return float(text)
        except ValueError:
            return text


class GHSLConnector(CSVConnector):
    """Connector for GHSL EU building stock CSV extracts.

    Source:
    https://ghsl.jrc.ec.europa.eu/
    """

    GHSL_COLUMN_MAP = {
        "GID": "building_id",
        "YEAR_BUILT": "year_built",
        "FLOOR_AREA": "floor_area_m2",
        "HEIGHT": "height_m",
        "USE_TYPE": "use_type",
        "COUNTRY": "country",
        "LATITUDE": "latitude",
        "LONGITUDE": "longitude",
    }

    def __init__(
        self,
        file_path: str | Path,
        delimiter: str = ",",
        max_rows: int | None = None,
    ) -> None:
        super().__init__(
            file_path=file_path,
            column_map=self.GHSL_COLUMN_MAP,
            required_columns=set(self.GHSL_COLUMN_MAP.values()),
            delimiter=delimiter,
            max_rows=max_rows,
        )

    def build_chunk_text(self, row: dict[str, Any]) -> str:
        """Create a natural-language building description from GHSL row fields."""
        return (
            f"Building {row.get('building_id')} in {row.get('country')} is a {row.get('use_type')} asset, "
            f"built in {row.get('year_built')}, with floor area {row.get('floor_area_m2')} m2 and height "
            f"{row.get('height_m')} m, located at ({row.get('latitude')}, {row.get('longitude')})."
        )
