"""Embodied carbon (A1-A3) from extracted quantities and the tenant's emission-factor library.

The IFC connector only extracts quantities (material, volume, area, length, mass, density); this
module computes carbon with the factors the tenant imported (`backend.db.emission_factors`).
No factor is built in: a material without a usable factor stays without a figure and says so.

Factor selection for one element (its primary material, the first IFC material):

1. Candidates: A1-A3 factors of `active` datasets, valid on the calculation date, whose licence
   allows commercial use (`usable_factors`).
2. Name match, case- and whitespace-insensitive, on the factor's `material_key` or one of its
   `aliases`: an exact match beats a partial one (a key found as whole words inside the material
   name, e.g. `concrete` in `Concrete C30/37`); partial matches are only used without an exact one.
3. The element's quantities must convert to the factor's declared unit (see `convert_quantity`);
   other candidates are skipped.
4. Among the remaining ones: data-quality tier `epd_specific` > `generic` > `default`, then the
   longest matched name, then the lowest dataset id, then the lowest factor id (deterministic).

Module D (beyond the system boundary) is stored on its own and never added to A1-A3 totals.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from backend.db import emission_factors as factors_db
from backend.db.database import Connection

STATUS_MATCHED = "matched"
STATUS_NO_FACTOR = "no_factor"
STATUS_NO_QUANTITY = "no_quantity"
STATUS_PENDING = "pending"
UNRESOLVED_STATUSES = (STATUS_NO_FACTOR, STATUS_NO_QUANTITY, STATUS_PENDING)

_TIER_RANK = {tier: rank for rank, tier in enumerate(factors_db.DATA_QUALITY_TIERS)}
_SPACES = re.compile(r"\s+")


def normalize_material(value: str | None) -> str:
    """Case-folded, trimmed, single-spaced material name."""
    return _SPACES.sub(" ", (value or "").casefold()).strip()


def _positive(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


@dataclass(frozen=True)
class Quantities:
    """What the model says about one element (None: unknown)."""

    material: str
    volume_m3: float | None = None
    area_m2: float | None = None
    length_m: float | None = None
    mass_kg: float | None = None
    density_kg_m3: float | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Quantities:
        return cls(
            material=str(row.get("material") or ""),
            volume_m3=_positive(row.get("volume_m3")),
            area_m2=_positive(row.get("area_m2")),
            length_m=_positive(row.get("length_m")),
            mass_kg=_positive(row.get("mass_kg")),
            density_kg_m3=_positive(row.get("density_kg_m3")),
        )


def _fmt(value: float) -> str:
    return f"{value:.6g}"


def _mass_kg(quantities: Quantities, factor: dict[str, Any]) -> tuple[float, str] | None:
    if quantities.mass_kg is not None:
        return quantities.mass_kg, f"mass {_fmt(quantities.mass_kg)} kg from the model"
    if quantities.volume_m3 is None:
        return None
    if quantities.density_kg_m3 is not None:
        mass = quantities.volume_m3 * quantities.density_kg_m3
        return mass, (
            f"volume {_fmt(quantities.volume_m3)} m3 x density {_fmt(quantities.density_kg_m3)} kg/m3 "
            f"(model) = {_fmt(mass)} kg"
        )
    density = _positive(factor.get("density_kg_m3"))
    if density is None:
        return None
    mass = quantities.volume_m3 * density
    return mass, (
        f"volume {_fmt(quantities.volume_m3)} m3 x density {_fmt(density)} kg/m3 (factor) = {_fmt(mass)} kg"
    )


def convert_quantity(quantities: Quantities, factor: dict[str, Any]) -> tuple[float, str] | None:
    """The element's quantity in the factor's declared unit and how it was obtained; None if impossible.

    m3, m2, m: the model's volume, area, length. piece: 1 per element. kg / t: the model's mass,
    else volume x density (the model's density first, then the factor's).
    """
    unit = factor["declared_unit"]
    if unit == "m3" and quantities.volume_m3 is not None:
        return quantities.volume_m3, f"volume {_fmt(quantities.volume_m3)} m3 from the model"
    if unit == "m2" and quantities.area_m2 is not None:
        return quantities.area_m2, f"area {_fmt(quantities.area_m2)} m2 from the model"
    if unit == "m" and quantities.length_m is not None:
        return quantities.length_m, f"length {_fmt(quantities.length_m)} m from the model"
    if unit == "piece":
        return 1.0, "1 element = 1 piece"
    if unit in {"kg", "t"}:
        mass = _mass_kg(quantities, factor)
        if mass is None:
            return None
        if unit == "t":
            return mass[0] / 1000.0, f"{mass[1]} = {_fmt(mass[0] / 1000.0)} t"
        return mass
    return None


def _match(material: str, factor: dict[str, Any]) -> tuple[int, int] | None:
    """(0 exact | 1 partial, -matched length) of the best name of `factor`, or None."""
    names = {normalize_material(factor.get("material_key")), *(normalize_material(a) for a in factor.get("aliases") or [])}
    names.discard("")
    if material in names:
        return 0, -len(material)
    partial = [
        len(name)
        for name in names
        if re.search(rf"(?<![0-9a-z]){re.escape(name)}(?![0-9a-z])", material)
    ]
    return (1, -max(partial)) if partial else None


@dataclass(frozen=True)
class Selection:
    factor: dict[str, Any]
    quantity: float
    conversion: str


def select_factor(quantities: Quantities, factors: Iterable[dict[str, Any]]) -> tuple[Selection | None, str]:
    """The factor to use for an element and a note; (None, reason) when there is none."""
    material = normalize_material(quantities.material)
    if not material or material == "unknown":
        return None, "No material in the model for this element."
    matched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for factor in factors:
        match = _match(material, factor)
        if match is not None:
            rank, length = match
            key = (rank, _TIER_RANK.get(factor["data_quality_tier"], len(_TIER_RANK)), length,
                   int(factor["dataset_id"]), int(factor["id"]))
            matched.append((key, factor))
    if not matched:
        return None, f"No emission factor for material '{quantities.material}' in the usable datasets."
    best_rank = min(key[0] for key, _ in matched)
    units: set[str] = set()
    for _key, factor in sorted((item for item in matched if item[0][0] == best_rank), key=lambda item: item[0]):
        converted = convert_quantity(quantities, factor)
        if converted is not None:
            return Selection(factor, converted[0], converted[1]), (
                "exact material match" if best_rank == 0 else f"partial material match on '{factor['material_key']}'"
            )
        units.add(factor["declared_unit"])
    return None, (
        f"Factors exist for '{quantities.material}' (declared unit: {', '.join(sorted(units))}) but the element "
        "has no quantity convertible to that unit (volume, area, length, mass or a density)."
    )


def calculate(quantities: Quantities, factors: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The result columns of one carbon report row."""
    selection, note = select_factor(quantities, factors)
    if selection is None:
        status = STATUS_NO_QUANTITY if note.startswith("Factors exist") else STATUS_NO_FACTOR
        return {"status": status, "calculation_note": note}
    factor = selection.factor
    module_d = factor.get("module_d_kgco2e_per_unit")
    return {
        "status": STATUS_MATCHED,
        "carbon_kgco2e": selection.quantity * float(factor["kgco2e_per_unit"]),
        "factor_source": f"{factor['dataset_name']} {factor['dataset_version']}",
        "factor_id": int(factor["id"]),
        "dataset_id": int(factor["dataset_id"]),
        "dataset_name": factor["dataset_name"],
        "dataset_version": factor["dataset_version"],
        "licence_name": factor["licence_name"],
        "data_quality_tier": factor["data_quality_tier"],
        "lifecycle_modules": factor["lifecycle_modules"],
        "declared_unit": factor["declared_unit"],
        "factor_kgco2e_per_unit": float(factor["kgco2e_per_unit"]),
        "quantity_declared": selection.quantity,
        "unit_conversion": selection.conversion,
        "module_d_kgco2e": None if module_d is None else selection.quantity * float(module_d),
        "calculation_note": note,
    }


def calculation_date() -> date:
    return datetime.now(UTC).date()


def recalculate(
    conn: Connection,
    *,
    project_id: int | None = None,
    report_ids: Sequence[int] | None = None,
    on_date: date | None = None,
    factors: Sequence[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Recompute the carbon rows of a project (or the given rows) from their stored quantities.

    Runs inside the caller's `tenant_tx`; returns the number of rows per status.
    """
    rows = factors_db.carbon_quantity_rows(conn, project_id=project_id, report_ids=report_ids)
    counts = {STATUS_MATCHED: 0, STATUS_NO_FACTOR: 0, STATUS_NO_QUANTITY: 0}
    if not rows:
        return counts
    if factors is None:
        factors = factors_db.usable_factors(conn, on_date or calculation_date())
    for row in rows:
        result = calculate(Quantities.from_row(row), factors)
        factors_db.save_carbon_result(conn, int(row["id"]), result)
        counts[result["status"]] += 1
    return counts


def recalculate_all(conn: Connection, on_date: date | None = None) -> dict[str, int]:
    """Recompute every carbon row visible in the transaction (all projects of the tenant)."""
    totals = {STATUS_MATCHED: 0, STATUS_NO_FACTOR: 0, STATUS_NO_QUANTITY: 0, "projects": 0}
    factors = factors_db.usable_factors(conn, on_date or calculation_date())
    for project_id in factors_db.projects_with_carbon_rows(conn):
        for status, count in recalculate(conn, project_id=project_id, factors=factors).items():
            totals[status] += count
        totals["projects"] += 1
    return totals
