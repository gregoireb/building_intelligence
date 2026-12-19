"""Audit retention settings validation and export encoding (no database)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.core import audit_retention
from backend.core.config import Settings, settings


@pytest.mark.parametrize(
    "overrides",
    [
        {"AUDIT_RETENTION_MIN_DAYS": 6},
        {"AUDIT_RETENTION_MIN_DAYS": 400, "AUDIT_RETENTION_DEFAULT_DAYS": 365},
        {"AUDIT_RETENTION_MAX_DAYS": 100, "AUDIT_RETENTION_DEFAULT_DAYS": 365},
        {"AUDIT_RETENTION_MAX_DAYS": 40_000},
        {"AUDIT_PURGE_INTERVAL_SECONDS": -1},
    ],
)
def test_invalid_audit_retention_settings_are_refused(overrides: dict[str, int]) -> None:
    with pytest.raises(ValidationError, match="AUDIT_"):
        Settings(**overrides)


def test_retention_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AUDIT_RETENTION_MIN_DAYS", 30)
    monkeypatch.setattr(settings, "AUDIT_RETENTION_MAX_DAYS", 400)
    assert audit_retention.validate_retention_days(30) == 30
    for bad in (29, 401):
        with pytest.raises(audit_retention.RetentionOutOfBoundsError):
            audit_retention.validate_retention_days(bad)


def test_csv_cells_neutralize_formulas_and_serialize_details() -> None:
    assert audit_retention._csv_cell("=1+1") == "'=1+1"
    assert audit_retention._csv_cell("@SUM(A1)") == "'@SUM(A1)"
    assert audit_retention._csv_cell("files.delete") == "files.delete"
    assert audit_retention._csv_cell(None) == ""
    assert audit_retention._csv_cell({"b": 1, "a": "x"}) == '{"a":"x","b":1}'
