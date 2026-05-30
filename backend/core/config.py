"""Centralized application settings for the Building Intelligence backend."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_CURRENT_FILE = Path(__file__).resolve()  # Current file anchor keeps path derivation stable across execution contexts.
_BACKEND_DIR = _CURRENT_FILE.parents[1]  # Backend directory anchor supports backend-local .env fallback loading.
_REPO_ROOT = _CURRENT_FILE.parents[2]  # Repository root anchor ensures shared paths resolve from one canonical base.
_DATA_DIR = _REPO_ROOT / "data"  # Data directory anchor centralizes all persisted runtime artifacts.
_PROJECT_FILES_DIR = _DATA_DIR / "projects"  # Project files directory anchor standardizes upload/read locations.
_DEFAULT_DB_PATH = _DATA_DIR / "building_intelligence.sqlite3"  # Default DB file anchor sets predictable SQLite location.


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env files."""

    model_config = SettingsConfigDict(
        env_file=(_REPO_ROOT / ".env", _BACKEND_DIR / ".env"),  # Load env from repo/backend to keep local runs consistent.
        env_file_encoding="utf-8",  # Keep UTF-8 so international paths and values are parsed safely.
        case_sensitive=False,  # Allow flexible env var casing across shells/CI systems.
        extra="ignore",  # Ignore unknown env vars to avoid startup failures from unrelated machine config.
    )

    REPO_ROOT: Path = _REPO_ROOT  # Repository root path drives deterministic relative path resolution across modules.
    DATA_DIR: Path = _DATA_DIR  # Data root centralizes sample/input/output storage under one controlled location.
    PROJECT_FILES_DIR: Path = _PROJECT_FILES_DIR  # Building/project files directory controls where ingested assets are stored/read.
    DB_PATH: Path = _DEFAULT_DB_PATH  # SQLite file path defines persistence location for metadata, chunks, and vectors.

    GROQ_API_KEY: str = ""  # Groq API credential enables LLM calls; empty disables remote generation until configured.
    GROQ_MODEL: str = "llama-3.1-8b-instant"  # LLM identifier sets response quality/cost/latency characteristics.
    EMBEDDING_MODEL: str = "all-MiniLM-L6-v2"  # Embedding model controls semantic retrieval quality and index compatibility.
    EMBEDDING_DIM: int = 384  # Embedding vector size must match the selected model to keep vector search valid.

    OCR_QUALITY_THRESHOLD: float = 0.6  # OCR quality cut-off decides when low-confidence extraction needs fallback/review.
    OCR_DPI: int = 300  # Rasterization DPI balances OCR accuracy against CPU time and memory usage.
    OCR_LANG: str = "eng+fra"  # OCR language pack list affects text recognition quality on multilingual reports.

    CHUNK_SIZE: int = 800  # Chunk size tunes context granularity; larger chunks keep context but reduce retrieval precision.
    CHUNK_OVERLAP: int = 120  # Chunk overlap preserves context continuity between adjacent chunks for better recall.

    ICE_FACTORS: dict[str, float] = Field(
        default_factory=lambda: {
            "concrete": 0.16,
            "steel": 1.37,
            "rebar": 1.4,
            "aluminium": 8.24,
            "glass": 1.0,
            "timber": 0.46,
            "brick": 0.22,
            "gypsum": 0.39,
            "insulation": 1.35,
        }
    )  # Material emission factors (kgCO2e/kg) directly drive CSRD embodied-carbon calculations.

    DEFECT_TAXONOMY: list[str] = Field(
        default_factory=lambda: [
            "fissure",
            "corrosion",
            "humidite",
            "spalling",
            "deformation",
            "autre",
        ]
    )  # Normalized defect labels keep cross-source analytics and filtering consistent.

    CORS_ORIGINS: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )  # Allowed frontend origins gate browser access and protect APIs from unwanted cross-origin calls.
    API_HOST: str = "0.0.0.0"  # API bind host controls network exposure (local only vs LAN/container accessible).
    API_PORT: int = 8000  # API port defines where clients, docs, and health checks reach the backend service.
    LOG_LEVEL: str = "INFO"  # Logging verbosity controls observability depth and runtime noise level.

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

    @field_validator("ICE_FACTORS", mode="before")
    @classmethod
    def _parse_ice_factors(cls, value: object) -> dict[str, float] | object:
        """Accept a JSON dictionary when ICE factors are provided via env vars."""
        if isinstance(value, str):
            loaded = json.loads(value)
            if not isinstance(loaded, dict):
                msg = "ICE_FACTORS JSON value must be a dictionary."
                raise ValueError(msg)
            return loaded
        return value

    @field_validator("DEFECT_TAXONOMY", mode="before")
    @classmethod
    def _parse_defect_taxonomy(cls, value: object) -> list[str] | object:
        """Accept JSON array or comma-separated defect labels from env vars."""
        if isinstance(value, str):
            candidate = value.strip()
            if not candidate:
                return []
            if candidate.startswith("["):
                loaded = json.loads(candidate)
                if not isinstance(loaded, list):
                    msg = "DEFECT_TAXONOMY JSON value must be a list."
                    raise ValueError(msg)
                return [str(item).strip() for item in loaded if str(item).strip()]
            return [item.strip() for item in candidate.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def _validate_chunk_settings(self) -> Settings:
        """Ensure chunk overlap remains strictly lower than chunk size."""
        if self.CHUNK_OVERLAP >= self.CHUNK_SIZE:
            msg = "CHUNK_OVERLAP must be strictly lower than CHUNK_SIZE."
            raise ValueError(msg)
        return self


settings = Settings()  # Singleton settings instance gives every module one validated, centralized configuration object.
