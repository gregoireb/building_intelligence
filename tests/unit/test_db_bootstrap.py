"""Tests for the startup database checks."""

from __future__ import annotations

import pytest

from backend.core.config import settings
from backend.db.bootstrap import prepare_database
from backend.db.migrate import MigrationError
from tests.conftest import ThrowAwayDatabase


def test_verify_mode_refuses_unmigrated_database(empty_database: ThrowAwayDatabase) -> None:
    assert settings.DB_MIGRATE_ON_STARTUP == "verify"
    with pytest.raises(MigrationError, match="pending migration"):
        prepare_database()


def test_apply_mode_migrates_then_verifies(
    empty_database: ThrowAwayDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DB_MIGRATE_ON_STARTUP", "apply")
    prepare_database()
    monkeypatch.setattr(settings, "DB_MIGRATE_ON_STARTUP", "verify")
    prepare_database()


def test_verify_mode_accepts_migrated_database(database_url: str) -> None:
    prepare_database()
