"""CSV import format of the emission-factor library. Values are fake test data."""

from __future__ import annotations

import pytest

from backend.modules.carbon.factor_csv import FactorCsvError, parse_factor_csv

HEADER = "material_key,declared_unit,kgco2e_per_unit,data_quality_tier"


def _errors(content: str, max_rows: int = 100) -> list[str]:
    with pytest.raises(FactorCsvError) as caught:
        parse_factor_csv(content.encode(), max_rows=max_rows)
    return caught.value.errors


def test_valid_file_with_optional_columns_and_bom() -> None:
    content = (
        "\ufeffMaterial_Key,declared_unit,kgco2e_per_unit,data_quality_tier,aliases,density_kg_m3,"
        "module_d_kgco2e_per_unit,epd_reference,source_uri\n"
        "Test concrete,m³,1.5,generic,beton|concrete mix,1000,-0.25,EPD-TEST-1,https://example.org/f/1\n"
        "\n"
        "Test steel,kg,2,epd_specific,,,,,\n"
    )
    rows = parse_factor_csv(content.encode(), max_rows=10)
    assert rows[0]["material_key"] == "Test concrete" and rows[0]["declared_unit"] == "m3"
    assert rows[0]["aliases"] == ["beton", "concrete mix"] and rows[0]["density_kg_m3"] == 1000.0
    assert rows[0]["module_d_kgco2e_per_unit"] == -0.25 and rows[0]["lifecycle_modules"] == "A1-A3"
    assert rows[1]["aliases"] == [] and rows[1]["density_kg_m3"] is None


def test_semicolon_separator() -> None:
    rows = parse_factor_csv(f"{HEADER.replace(',', ';')}\nx;piece;3;default\n".encode(), max_rows=10)
    assert rows == [
        {
            "material_key": "x", "declared_unit": "piece", "kgco2e_per_unit": 3.0, "data_quality_tier": "default",
            "lifecycle_modules": "A1-A3", "module_d_kgco2e_per_unit": None, "density_kg_m3": None,
            "category": None, "aliases": [], "epd_reference": None, "source_uri": None,
        }
    ]


def test_header_problems_are_reported() -> None:
    errors = _errors("material_key,declared_unit,price\nx,kg,1\n")
    assert any("Unknown column(s): price" in e for e in errors)
    assert any("Missing required column(s): kgco2e_per_unit, data_quality_tier" in e for e in errors)


def test_every_bad_row_is_reported_and_nothing_is_returned() -> None:
    errors = _errors(
        f"{HEADER},density_kg_m3,source_uri\n"
        "ok,kg,1,generic,,\n"
        ",kg,1,generic,,\n"
        "a,litre,1,generic,,\n"
        "b,kg,nan,generic,,\n"
        "c,kg,1,best,,\n"
        "d,kg,1,generic,-3,\n"
        "e,kg,1,generic,,ftp://x\n"
        "OK,KG,2,generic,,\n"
        "short,kg\n"
    )
    assert [e.split(":")[0] for e in errors] == [f"Line {n}" for n in range(3, 11)]
    assert "same material_key" in errors[6]


def test_limits() -> None:
    assert _errors(f"{HEADER}\na,kg,1,generic\nb,kg,1,generic\n", max_rows=1) == ["Too many rows: at most 1 factors per import."]
    assert _errors(f"{HEADER}\n") == ["The file has no factor row."]
    assert _errors("") == ["The file is empty."]
    with pytest.raises(FactorCsvError):
        parse_factor_csv(b"\xff\xfe\x00", max_rows=1)
