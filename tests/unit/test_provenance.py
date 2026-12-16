"""Unit tests for AI provenance markers (EU AI Act Art. 50)."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.api.schemas import AIProvenance, ChatExportMetadata
from backend.core.config import settings
from backend.core.provenance import build_ai_provenance, build_export_metadata, legacy_ai_provenance


def test_build_ai_provenance_uses_configured_provider_and_model(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_PROVIDER", "anthropic")
    monkeypatch.setattr(settings, "LLM_MODEL", "claude-test-model")
    monkeypatch.setattr(settings, "APP_VERSION", "9.9.9")
    generated_at = datetime(2026, 8, 2, 12, 0, tzinfo=timezone.utc)

    provenance = build_ai_provenance(generated_at)

    assert provenance == {
        "ai_generated": True,
        "generated_by": {"provider": "anthropic", "model": "claude-test-model"},
        "generated_at": "2026-08-02T12:00:00+00:00",
        "system": settings.APP_NAME,
        "system_version": "9.9.9",
    }
    # The record must round-trip through the public API schema.
    assert AIProvenance.model_validate(provenance).generated_by.model == "claude-test-model"


def test_build_ai_provenance_defaults_to_current_utc_time() -> None:
    provenance = build_ai_provenance()
    parsed = datetime.fromisoformat(provenance["generated_at"])
    assert parsed.tzinfo is not None
    assert provenance["ai_generated"] is True


def test_legacy_provenance_is_still_marked_ai_generated() -> None:
    created_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
    provenance = legacy_ai_provenance(created_at)
    assert provenance["ai_generated"] is True
    assert provenance["generated_by"] is None
    assert provenance["generated_at"] == created_at.isoformat()
    assert AIProvenance.model_validate(provenance).system == settings.APP_NAME


def test_export_metadata_flags_ai_generated_content() -> None:
    metadata = build_export_metadata()
    assert metadata["contains_ai_generated_content"] is True
    assert "AI system" in metadata["disclosure"]
    ChatExportMetadata.model_validate(metadata)
