"""Unit tests for AI provenance markers (EU AI Act Art. 50)."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.api.schemas import AIProvenance, ChatExportMetadata
from backend.core.config import settings
from backend.core.provenance import (
    build_ai_provenance,
    build_error_provenance,
    build_export_metadata,
    build_reply_provenance,
    legacy_ai_provenance,
)


def test_build_ai_provenance_uses_configured_provider_and_model(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_PROVIDER", "anthropic")
    monkeypatch.setattr(settings, "LLM_MODEL", "claude-test-model")
    monkeypatch.setattr(settings, "APP_VERSION", "9.9.9")
    generated_at = datetime(2026, 8, 2, 12, 0, tzinfo=timezone.utc)

    provenance = build_ai_provenance(generated_at)

    assert provenance["ai_generated"] is True
    assert provenance["reply_kind"] == "llm_answer"
    assert provenance["generated_by"] == {"provider": "anthropic", "model": "claude-test-model", "model_version": None}
    assert provenance["generated_at"] == "2026-08-02T12:00:00+00:00"
    assert provenance["system"] == settings.APP_NAME
    assert provenance["system_version"] == "9.9.9"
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


def _generation(**overrides) -> dict:
    generation = {
        "reply_kind": "llm_answer",
        "models_reported": ["mistral-large-2411"],
        "llm_calls": 2,
        "finish_reason": "stop",
        "usage": {"input_tokens": 120, "output_tokens": 30},
        "tool_calls": [{"name": "vector_search", "args": {"query": "cracks"}}],
        "retrieved_chunks": [{"id": 7, "sha256": "a" * 64, "distance": 0.2}],
        "prompts": [{"template": "agent_system", "version": "agent-v1", "sha256": "b" * 64}],
    }
    return {**generation, **overrides}


def test_reply_provenance_records_reported_model_prompts_retrieval_and_tools(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mistral")
    monkeypatch.setattr(settings, "LLM_MODEL", "mistral-large-latest")
    monkeypatch.setattr(settings, "AGENT_RETRIEVAL_TOP_K", 8)

    provenance = build_reply_provenance(_generation(), route="vector_search")

    assert provenance["schema_version"] == 2
    assert provenance["ai_generated"] is True
    assert provenance["generated_by"] == {
        "provider": "mistral",
        "model": "mistral-large-latest",
        "model_version": "mistral-large-2411",
    }
    assert provenance["llm"]["models_reported"] == ["mistral-large-2411"]
    assert provenance["llm"]["calls"] == 2
    assert provenance["llm"]["usage"] == {"input_tokens": 120, "output_tokens": 30}
    assert provenance["prompts"][0]["version"] == "agent-v1"
    retrieval = provenance["retrieval"]
    assert retrieval["top_k"] == 8
    assert retrieval["embedding_model"] == settings.EMBEDDING_MODEL
    assert retrieval["distance_metric"] == "cosine"
    assert retrieval["route"] == "vector_search"
    assert retrieval["chunks"] == [{"id": 7, "sha256": "a" * 64, "distance": 0.2}]
    assert provenance["tool_calls"] == [{"name": "vector_search", "args": {"query": "cracks"}}]
    parsed = AIProvenance.model_validate(provenance)
    assert parsed.generated_by.model_version == "mistral-large-2411"
    assert parsed.reply_kind == "llm_answer"


def test_canned_and_refusal_replies_are_not_marked_ai_generated() -> None:
    for kind in ("canned", "refusal"):
        provenance = build_reply_provenance(_generation(reply_kind=kind))
        assert provenance["ai_generated"] is False
        assert provenance["reply_kind"] == kind
        assert provenance["generated_by"] is None
        # The LLM calls whose output was discarded are still traced.
        assert provenance["llm"]["calls"] == 2


def test_canned_reply_without_llm_call_has_no_llm_block() -> None:
    provenance = build_reply_provenance({"reply_kind": "canned"})
    assert provenance["ai_generated"] is False
    assert provenance["llm"] is None


def test_error_provenance_is_not_ai_generated() -> None:
    provenance = build_error_provenance("timeout")
    assert provenance["ai_generated"] is False
    assert provenance["reply_kind"] == "error"
    assert provenance["error"] == "timeout"
    assert AIProvenance.model_validate(provenance).generated_by is None


def test_export_metadata_can_flag_exports_without_ai_content() -> None:
    metadata = build_export_metadata(contains_ai_generated_content=False)
    assert ChatExportMetadata.model_validate(metadata).contains_ai_generated_content is False
