"""CSV format of an emission-factor import (one dataset per file, validated all or nothing).

UTF-8 (a BOM is accepted), comma- or semicolon-separated, one header row, `.` as decimal
separator. Columns (header names are case-insensitive; unknown columns are refused):

| Column                      | Required | Content                                                         |
|-----------------------------|----------|-----------------------------------------------------------------|
| `material_key`              | yes      | material name matched against IFC material names                |
| `declared_unit`             | yes      | `kg`, `t`, `m3`, `m2`, `m` or `piece`                           |
| `kgco2e_per_unit`           | yes      | kgCO2e per declared unit for `lifecycle_modules` (finite number) |
| `data_quality_tier`         | yes      | `epd_specific`, `generic` or `default`                          |
| `lifecycle_modules`         | no       | default `A1-A3` (only A1-A3 factors are used for calculations)  |
| `module_d_kgco2e_per_unit`  | no       | module D per declared unit, kept apart from A1-A3               |
| `density_kg_m3`             | no       | > 0; converts a volume to a mass for `kg` / `t` factors         |
| `category`                  | no       | free text (e.g. `concrete`, `metals`)                           |
| `aliases`                   | no       | other material names, separated by `|`                          |
| `epd_reference`             | no       | EPD registration number or reference                            |
| `source_uri`                | no       | http(s) link to the factor's source record                      |
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from typing import Any

from backend.db.emission_factors import DATA_QUALITY_TIERS, DECLARED_UNITS, DEFAULT_LIFECYCLE_MODULES

REQUIRED_COLUMNS = ("material_key", "declared_unit", "kgco2e_per_unit", "data_quality_tier")
OPTIONAL_COLUMNS = (
    "lifecycle_modules",
    "module_d_kgco2e_per_unit",
    "density_kg_m3",
    "category",
    "aliases",
    "epd_reference",
    "source_uri",
)
COLUMNS = (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS)
MAX_ERRORS = 50
_UNIT_SYNONYMS = {"m³": "m3", "m²": "m2", "pcs": "piece", "unit": "piece", "units": "piece", "pieces": "piece"}


@dataclass
class FactorCsvError(ValueError):
    """The file is refused; `errors` lists the problems (line numbers are 1-based, header = 1)."""

    errors: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return "; ".join(self.errors)


def _text(value: str | None, limit: int) -> str | None:
    text = (value or "").strip()
    if len(text) > limit:
        raise ValueError(f"longer than {limit} characters")
    return text or None


def _number(value: str | None, *, required: bool, positive: bool = False) -> float | None:
    text = (value or "").strip()
    if not text:
        if required:
            raise ValueError("a number is required")
        return None
    number = float(text)  # ValueError on garbage
    if not math.isfinite(number):
        raise ValueError("must be a finite number")
    if positive and number <= 0:
        raise ValueError("must be greater than 0")
    return number


def _row(raw: dict[str, str | None]) -> tuple[dict[str, Any], list[str]]:
    row: dict[str, Any] = {}
    problems: list[str] = []

    def check(column: str, parse: Any) -> None:
        try:
            row[column] = parse(raw.get(column))
        except ValueError as exc:
            problems.append(f"{column}: {exc}" if str(exc) else f"{column}: invalid value")

    def material(value: str | None) -> str:
        text = _text(value, 200)
        if not text:
            raise ValueError("required")
        return text

    def unit(value: str | None) -> str:
        text = (value or "").strip().lower()
        text = _UNIT_SYNONYMS.get(text, text)
        if text not in DECLARED_UNITS:
            raise ValueError(f"must be one of {', '.join(DECLARED_UNITS)}")
        return text

    def tier(value: str | None) -> str:
        text = (value or "").strip().lower()
        if text not in DATA_QUALITY_TIERS:
            raise ValueError(f"must be one of {', '.join(DATA_QUALITY_TIERS)}")
        return text

    def modules(value: str | None) -> str:
        return _text(value, 50) or DEFAULT_LIFECYCLE_MODULES

    def aliases(value: str | None) -> list[str]:
        names = [name.strip() for name in (value or "").split("|") if name.strip()]
        if len(names) > 50 or any(len(name) > 200 for name in names):
            raise ValueError("at most 50 aliases of 200 characters")
        return names

    def uri(value: str | None) -> str | None:
        text = _text(value, 2000)
        if text and not text.lower().startswith(("http://", "https://")):
            raise ValueError("must be an http(s) URL")
        return text

    check("material_key", material)
    check("declared_unit", unit)
    check("kgco2e_per_unit", lambda v: _number(v, required=True))
    check("data_quality_tier", tier)
    check("lifecycle_modules", modules)
    check("module_d_kgco2e_per_unit", lambda v: _number(v, required=False))
    check("density_kg_m3", lambda v: _number(v, required=False, positive=True))
    check("category", lambda v: _text(v, 200))
    check("aliases", aliases)
    check("epd_reference", lambda v: _text(v, 500))
    check("source_uri", uri)
    return row, problems


def parse_factor_csv(content: bytes, *, max_rows: int) -> list[dict[str, Any]]:
    """Validated factor rows of a CSV file; raises FactorCsvError listing every problem found."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FactorCsvError(["The file is not UTF-8 text."]) from exc
    first_line = text.split("\n", 1)[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration as exc:
        raise FactorCsvError(["The file is empty."]) from exc
    columns = [name.strip().lower() for name in header]
    errors: list[str] = []
    unknown = sorted(set(columns) - set(COLUMNS))
    missing = [name for name in REQUIRED_COLUMNS if name not in columns]
    duplicated = sorted({name for name in columns if columns.count(name) > 1})
    if unknown:
        errors.append(f"Unknown column(s): {', '.join(unknown)}. Allowed: {', '.join(COLUMNS)}.")
    if missing:
        errors.append(f"Missing required column(s): {', '.join(missing)}.")
    if duplicated:
        errors.append(f"Duplicated column(s): {', '.join(duplicated)}.")
    if errors:
        raise FactorCsvError(errors)

    rows: list[dict[str, Any]] = []
    seen: dict[tuple[str, str, str], int] = {}
    for line_number, values in enumerate(reader, start=2):
        if not any(value.strip() for value in values):
            continue  # blank line
        if len(rows) >= max_rows:
            raise FactorCsvError([f"Too many rows: at most {max_rows} factors per import."])
        if len(values) != len(columns):
            errors.append(f"Line {line_number}: {len(values)} value(s) for {len(columns)} column(s).")
        else:
            row, problems = _row(dict(zip(columns, values, strict=True)))
            if problems:
                errors.extend(f"Line {line_number}: {problem}" for problem in problems)
            else:
                key = (row["material_key"].casefold(), row["declared_unit"], row["lifecycle_modules"])
                if key in seen:
                    errors.append(
                        f"Line {line_number}: same material_key, declared_unit and lifecycle_modules as line {seen[key]}."
                    )
                else:
                    seen[key] = line_number
                    rows.append(row)
        if len(errors) >= MAX_ERRORS:
            errors.append(f"Stopped after {MAX_ERRORS} errors.")
            break
    if errors:
        raise FactorCsvError(errors)
    if not rows:
        raise FactorCsvError(["The file has no factor row."])
    return rows
