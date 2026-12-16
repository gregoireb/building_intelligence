"""Tests for the startup database checks (migrations + runtime-role guard)."""

from __future__ import annotations

import pytest

from backend.core.config import settings
from backend.db.bootstrap import UnsafeDatabaseRoleError, prepare_database
from backend.db.migrate import MigrationError, upgrade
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


@pytest.mark.parametrize(
    ("runtime", "reason"),
    [("admin_url", "superuser"), ("owner_url", "owns application tables")],
)
def test_guard_rejects_privileged_runtime_role(
    empty_database: ThrowAwayDatabase, monkeypatch: pytest.MonkeyPatch, runtime: str, reason: str
) -> None:
    upgrade(empty_database.owner_url)
    monkeypatch.setattr(settings, "DATABASE_URL", getattr(empty_database, runtime))
    with pytest.raises(UnsafeDatabaseRoleError, match=reason):
        prepare_database()

    monkeypatch.setattr(settings, "DB_ALLOW_PRIVILEGED_RUNTIME_ROLE", True)
    prepare_database()
