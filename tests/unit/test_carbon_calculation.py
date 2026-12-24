"""Factor selection and unit conversion of the carbon module (pure functions).

Every factor value here is fake test data, not a real emission factor.
"""

from __future__ import annotations

from typing import Any

import pytest

from backend.modules.carbon.calculation import Quantities, calculate, convert_quantity, select_factor


def _factor(id_: int, key: str, unit: str = "m3", value: float = 10.0, tier: str = "generic", **extra: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "dataset_id": extra.pop("dataset_id", 1),
        "material_key": key,
        "aliases": extra.pop("aliases", []),
        "declared_unit": unit,
        "kgco2e_per_unit": value,
        "lifecycle_modules": "A1-A3",
        "module_d_kgco2e_per_unit": extra.pop("module_d", None),
        "data_quality_tier": tier,
        "density_kg_m3": extra.pop("density", None),
        "dataset_name": "Fake dataset",
        "dataset_version": "0.1",
        "licence_name": "Test licence",
        **extra,
    }


def test_tier_hierarchy_among_equal_matches() -> None:
    factors = [
        _factor(1, "concrete", tier="default"),
        _factor(2, "concrete", tier="epd_specific", dataset_id=2),
        _factor(3, "concrete", tier="generic", dataset_id=3),
    ]
    selection, _note = select_factor(Quantities("Concrete", volume_m3=2.0), factors)
    assert selection is not None and selection.factor["id"] == 2


def test_exact_match_beats_partial_and_longest_partial_wins() -> None:
    factors = [_factor(1, "concrete", tier="epd_specific"), _factor(2, "concrete c30/37", tier="default")]
    selection, note = select_factor(Quantities("Concrete C30/37", volume_m3=1.0), factors)
    assert selection is not None and selection.factor["id"] == 2 and note == "exact material match"

    factors = [_factor(1, "concrete"), _factor(2, "reinforced concrete")]
    selection, note = select_factor(Quantities("Reinforced concrete slab", volume_m3=1.0), factors)
    assert selection is not None and selection.factor["id"] == 2 and "partial" in note


def test_aliases_and_case_insensitive_names() -> None:
    factors = [_factor(1, "timber", aliases=["Glulam", "wood"])]
    assert select_factor(Quantities("  GLULAM ", volume_m3=1.0), factors)[0] is not None


def test_partial_match_needs_whole_words() -> None:
    factors = [_factor(1, "ash")]
    selection, note = select_factor(Quantities("Glass", volume_m3=1.0), factors)
    assert selection is None and "No emission factor" in note


def test_deterministic_tie_break_on_dataset_then_factor_id() -> None:
    factors = [_factor(9, "steel", dataset_id=5), _factor(7, "steel", dataset_id=5), _factor(8, "steel", dataset_id=4)]
    for ordering in (factors, list(reversed(factors))):
        selection, _ = select_factor(Quantities("steel", volume_m3=1.0), ordering)
        assert selection is not None and selection.factor["id"] == 8


@pytest.mark.parametrize(
    ("quantities", "factor", "expected"),
    [
        (Quantities("x", volume_m3=2.0), _factor(1, "x", "m3"), 2.0),
        (Quantities("x", area_m2=3.0), _factor(1, "x", "m2"), 3.0),
        (Quantities("x", length_m=4.0), _factor(1, "x", "m"), 4.0),
        (Quantities("x"), _factor(1, "x", "piece"), 1.0),
        (Quantities("x", mass_kg=50.0, volume_m3=9.0), _factor(1, "x", "kg", density=1000.0), 50.0),
        (Quantities("x", volume_m3=2.0, density_kg_m3=100.0), _factor(1, "x", "kg", density=1000.0), 200.0),
        (Quantities("x", volume_m3=2.0), _factor(1, "x", "kg", density=1000.0), 2000.0),
        (Quantities("x", volume_m3=2.0), _factor(1, "x", "t", density=1000.0), 2.0),
        (Quantities("x", volume_m3=2.0), _factor(1, "x", "kg"), None),
        (Quantities("x", area_m2=2.0), _factor(1, "x", "m3"), None),
    ],
)
def test_unit_conversion(quantities: Quantities, factor: dict[str, Any], expected: float | None) -> None:
    converted = convert_quantity(quantities, factor)
    if expected is None:
        assert converted is None
    else:
        assert converted is not None and converted[0] == pytest.approx(expected)


def test_calculate_records_provenance_and_keeps_module_d_apart() -> None:
    result = calculate(
        Quantities("Steel", volume_m3=0.5),
        [_factor(4, "steel", "kg", value=2.0, density=1000.0, module_d=-0.5, epd_reference="EPD-TEST-1")],
    )
    assert result["status"] == "matched"
    assert result["carbon_kgco2e"] == pytest.approx(1000.0)  # 0.5 m3 x 1000 kg/m3 x 2.0
    assert result["module_d_kgco2e"] == pytest.approx(-250.0)  # never added to the A1-A3 figure
    assert (result["factor_id"], result["dataset_name"], result["dataset_version"]) == (4, "Fake dataset", "0.1")
    assert (result["licence_name"], result["data_quality_tier"], result["declared_unit"]) == ("Test licence", "generic", "kg")
    assert "density 1000 kg/m3 (factor)" in result["unit_conversion"]


def test_no_factor_and_no_quantity_are_explicit() -> None:
    no_factor = calculate(Quantities("Unobtainium", volume_m3=1.0), [_factor(1, "steel")])
    assert no_factor["status"] == "no_factor" and "carbon_kgco2e" not in no_factor
    no_quantity = calculate(Quantities("Steel"), [_factor(1, "steel", "kg")])
    assert no_quantity["status"] == "no_quantity" and "declared unit: kg" in no_quantity["calculation_note"]
    unknown = calculate(Quantities("unknown", volume_m3=1.0), [_factor(1, "unknown")])
    assert unknown["status"] == "no_factor"
    assert calculate(Quantities("Concrete", volume_m3=1.0), [])["status"] == "no_factor"  # no silent fallback
