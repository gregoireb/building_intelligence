"""Centralized application settings for the Building Intelligence backend."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from backend.core.embedding_constants import DEFAULT_EMBEDDING_MODEL
from backend.core.paths import EVAL_DATA_DIR, REPO_ROOT


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env files."""

    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env", REPO_ROOT / "backend" / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    DATABASE_URL: str = (
        "postgresql://building:building@localhost:5432/building_intelligence"
    )

    # LLM provider: "mistral" (default) or "anthropic".
    LLM_PROVIDER: str = "mistral"
    LLM_MODEL: str = "mistral-large-latest"
    LLM_TEMPERATURE: float = 0.0
    LLM_TIMEOUT_SECONDS: int = 60
    MISTRAL_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    AGENT_RECURSION_LIMIT: int = 25
    EMBEDDING_MODEL: str = DEFAULT_EMBEDDING_MODEL
    EMBEDDING_BATCH_SIZE: int = 32
    PIPELINE_TIMEOUT_SECONDS: int = 60

    OCR_QUALITY_THRESHOLD: float = 0.6
    OCR_DPI: int = 300
    OCR_LANG: str = "eng+fra"

    CHUNK_SIZE: int = 800
    CHUNK_OVERLAP: int = 120

    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    LOG_LEVEL: str = "INFO"
    GEOPORTAIL_GEOCODE_URL: str = "https://apiv4.geoportail.lu/geocode/search"
    GEOPORTAIL_PARCELS_URL: str = "https://features.geoportail.lu/collections/359/items"
    GEOPORTAIL_WFS_URL: str = "https://map.geoportail.lu/geowebcache/service/wfs"
    GEOPORTAIL_WFS_TYPENAME: str = "cadastre:batiments"
    GEOPORTAIL_TIMEOUT_SECONDS: int = 20
    GEOPORTAIL_MAX_FEATURES: int = 5

    # QA evaluation harness (backend/eval, see docs/eval.md).
    EVAL_DATASET_PATH: Path = EVAL_DATA_DIR / "qa_seed.yaml"
    EVAL_OUTPUT_DIR: Path = EVAL_DATA_DIR / "results"
    EVAL_TOP_K: int = 5
    # Minimum share of an expected quote a retrieved chunk must contain to count as a hit
    # (quotes can straddle chunk boundaries, so an exact substring match is too strict).
    EVAL_QUOTE_MATCH_THRESHOLD: float = 0.6

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> list[str] | object:
        """Accept JSON array or comma-separated origins from env vars."""
        if isinstance(value, str):
            candidate = value.strip()
            if not candidate:
                return []
            if candidate.startswith("["):
                loaded = json.loads(candidate)
                if not isinstance(loaded, list):
                    msg = "CORS_ORIGINS JSON value must be a list."
                    raise ValueError(msg)
                return [str(origin).strip() for origin in loaded if str(origin).strip()]
            return [origin.strip() for origin in candidate.split(",") if origin.strip()]
        return value

    @field_validator("LLM_PROVIDER", mode="before")
    @classmethod
    def _normalize_provider(cls, value: object) -> object:
        """Normalize provider names so `Mistral` and `mistral` are equivalent."""
        return value.strip().lower() if isinstance(value, str) else value


settings = Settings()
