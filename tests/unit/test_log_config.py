"""Unit tests for log redaction and request id correlation."""

from __future__ import annotations

import logging

from backend.core.log_config import RequestContextFilter, redact, request_id_var

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEyMyJ9.c2lnbmF0dXJlLXZhbHVl"


def test_redacts_bearer_tokens_jwts_keys_and_db_passwords() -> None:
    text = (
        f"Authorization: Bearer {JWT} raw={JWT} api_key=sk-live-123 "
        "password: hunter2 url=postgresql://building:s3cr3t@db:5432/bi"
    )
    redacted = redact(text)

    assert JWT not in redacted
    assert "sk-live-123" not in redacted
    assert "hunter2" not in redacted
    assert "s3cr3t" not in redacted
    assert "postgresql://building:[REDACTED]@db:5432/bi" in redacted
    assert "Bearer [REDACTED]" in redacted


def test_filter_adds_request_id_and_masks_message_args() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "token %s", (f"Bearer {JWT}",), None)
    token = request_id_var.set("req-12345678")
    try:
        assert RequestContextFilter().filter(record)
    finally:
        request_id_var.reset(token)

    assert record.request_id == "req-12345678"
    assert JWT not in record.getMessage()


def test_redacts_redis_url_passwords() -> None:
    redacted = redact("redis://:p4ss@redis:6379/0 and rediss://app:t0ken@cache:6380")
    assert "p4ss" not in redacted
    assert "t0ken" not in redacted
    assert "redis://:[REDACTED]@redis:6379/0" in redacted
    assert "rediss://app:[REDACTED]@cache:6380" in redacted
