"""Unit tests for the startup security guard and security-related settings validation."""

from __future__ import annotations

import logging

import pytest

from backend.core.config import Settings
from backend.core.startup_checks import (
    InsecureConfigurationError,
    enforce_security_baseline,
    find_security_problems,
)

STRONG_DB_URL = "postgresql://building:Zq8v3LrT9wXk2Pn@db:5432/building_intelligence"


def _settings(**overrides) -> Settings:
    values = {
        "ENVIRONMENT": "prod",
        "AUTH_ENABLED": True,
        "OIDC_ISSUER_URL": "https://sso.example.com/realms/building",
        "OIDC_AUDIENCE": "building-intelligence",
        "DATABASE_URL": STRONG_DB_URL,
        "CORS_ORIGINS": "https://bi.example.com",
        "HSTS_ENABLED": True,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_secure_production_settings_pass() -> None:
    config = _settings()
    assert find_security_problems(config) == []
    enforce_security_baseline(config)


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"AUTH_ENABLED": False}, "AUTH_ENABLED"),
        ({"DATABASE_URL": "postgresql://building:building@db:5432/bi"}, "weak password"),
        ({"DATABASE_URL": "postgresql://building:short@db:5432/bi"}, "weak password"),
        ({"DATABASE_URL": "postgresql://building@db:5432/bi"}, "weak password"),
        ({"CORS_ORIGINS": "*"}, "explicit origins"),
        ({"CORS_ORIGINS": "http://localhost:5173"}, "localhost"),
        ({"OIDC_ISSUER_URL": "http://sso.example.com/realms/building"}, "https"),
        ({"AUTH_ENFORCEMENT": "log"}, "AUTH_ENFORCEMENT"),
        ({"AUTH_ENFORCEMENT": "OFF"}, "AUTH_ENFORCEMENT"),
    ],
)
def test_insecure_settings_stop_production_startup(overrides: dict, fragment: str) -> None:
    config = _settings(**overrides)

    with pytest.raises(InsecureConfigurationError, match=fragment) as exc_info:
        enforce_security_baseline(config)
    # The error names the problem but never echoes the secret itself.
    assert "Zq8v3LrT9wXk2Pn" not in str(exc_info.value)


@pytest.mark.parametrize("environment", ["staging", "production", "Prod"])
def test_strict_environments_and_aliases(environment: str) -> None:
    config = _settings(ENVIRONMENT=environment, AUTH_ENABLED=False)
    assert config.is_strict_environment
    with pytest.raises(InsecureConfigurationError):
        enforce_security_baseline(config)


@pytest.mark.parametrize("environment", ["dev", "test", "development"])
def test_dev_and_test_only_warn(environment: str, caplog: pytest.LogCaptureFixture) -> None:
    config = _settings(
        ENVIRONMENT=environment,
        AUTH_ENABLED=False,
        DATABASE_URL="postgresql://building:building@localhost:5432/bi",
    )
    with caplog.at_level(logging.WARNING, logger="backend.core.startup_checks"):
        enforce_security_baseline(config)

    assert not config.is_strict_environment
    assert "AUTH_ENABLED" in caplog.text
    assert "building:building" not in caplog.text


def test_unknown_environment_is_rejected() -> None:
    with pytest.raises(ValueError):
        _settings(ENVIRONMENT="qa")


def test_cors_wildcard_with_credentials_is_rejected_in_any_environment() -> None:
    with pytest.raises(ValueError, match="CORS"):
        _settings(ENVIRONMENT="dev", CORS_ORIGINS="*", CORS_ALLOW_CREDENTIALS=True)


def test_api_docs_default_off_in_production() -> None:
    assert _settings().api_docs_enabled is False
    assert _settings(ENVIRONMENT="dev").api_docs_enabled is True
    assert _settings(API_DOCS_ENABLED=True).api_docs_enabled is True


def test_upload_extensions_are_normalized() -> None:
    config = _settings(ALLOWED_UPLOAD_EXTENSIONS="PDF, .IFC")
    assert config.ALLOWED_UPLOAD_EXTENSIONS == [".pdf", ".ifc"]
