"""Unit tests for the startup security guard and security-related settings validation."""

from __future__ import annotations

import logging

import pytest

from backend.core.config import Settings
from backend.core.startup_checks import (
    InsecureConfigurationError,
    enforce_security_baseline,
    find_security_problems,
    security_warnings,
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


def test_memory_rate_limit_store_with_several_instances_refuses_prod() -> None:
    problems = find_security_problems(_settings(API_INSTANCES=3))
    assert any("RATE_LIMIT_STORE must be 'redis'" in problem for problem in problems)
    with pytest.raises(InsecureConfigurationError, match="API_INSTANCES=3"):
        enforce_security_baseline(_settings(API_INSTANCES=3))


def test_redis_store_or_single_instance_is_accepted() -> None:
    assert find_security_problems(_settings()) == []
    redis_settings = _settings(API_INSTANCES=4, RATE_LIMIT_STORE="redis", REDIS_URL="redis://:pw@r:6379/0")
    assert find_security_problems(redis_settings) == []
    assert find_security_problems(_settings(API_INSTANCES=4, RATE_LIMIT_ENABLED=False)) == []


def test_rate_limit_store_warnings() -> None:
    assert any("RATE_LIMIT_STORE=memory" in w for w in security_warnings(_settings()))
    no_password = _settings(RATE_LIMIT_STORE="redis", REDIS_URL="redis://redis:6379/0")
    assert any("no password" in w for w in security_warnings(no_password))
    fail_open = _settings(
        RATE_LIMIT_STORE="redis",
        REDIS_URL="rediss://:pw@redis:6380/0",
        RATE_LIMIT_ON_STORE_ERROR="open",
        LOCAL_AUTH_ENABLED=True,
    )
    assert any("RATE_LIMIT_ON_STORE_ERROR=open" in w for w in security_warnings(fail_open))
    secure = _settings(RATE_LIMIT_STORE="redis", REDIS_URL="rediss://:pw@redis:6380/0", UPLOAD_SCAN="clamav")
    assert security_warnings(secure) == []


def test_upload_scanner_fail_open_refuses_prod() -> None:
    assert find_security_problems(_settings(UPLOAD_SCAN="clamav")) == []
    assert find_security_problems(_settings(UPLOAD_SCAN="clamav", UPLOAD_SCAN_ON_ERROR="reject")) == []
    with pytest.raises(InsecureConfigurationError, match="UPLOAD_SCAN_ON_ERROR"):
        enforce_security_baseline(_settings(UPLOAD_SCAN="clamav", UPLOAD_SCAN_ON_ERROR="accept"))
    # Only a warning in dev, where accepting unscanned files keeps local work going.
    assert any(
        "UPLOAD_SCAN_ON_ERROR" in problem
        for problem in find_security_problems(_settings(ENVIRONMENT="dev", UPLOAD_SCAN="clamav", UPLOAD_SCAN_ON_ERROR="accept"))
    )
    enforce_security_baseline(_settings(ENVIRONMENT="dev", UPLOAD_SCAN="clamav", UPLOAD_SCAN_ON_ERROR="accept"))


def test_upload_scan_and_parser_sandbox_warnings() -> None:
    assert any("UPLOAD_SCAN=none" in w for w in security_warnings(_settings()))
    assert any("PARSER_SANDBOX_ENABLED=false" in w for w in security_warnings(_settings(PARSER_SANDBOX_ENABLED=False)))
    assert not any("UPLOAD_SCAN" in w for w in security_warnings(_settings(UPLOAD_SCAN="clamav")))
