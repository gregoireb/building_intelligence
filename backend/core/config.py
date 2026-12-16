"""Centralized application settings for the Building Intelligence backend."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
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

    # System identity, stamped on AI-generated content (EU AI Act Art. 50 provenance).
    APP_NAME: str = "Building Intelligence"
    APP_VERSION: str = "0.1.0"

    # Runtime connection (API, workers): the `bi_app` role, NOSUPERUSER NOBYPASSRLS, DML only.
    DATABASE_URL: str = "postgresql://bi_app:bi_app@localhost:5432/building_intelligence"
    # Schema owner (`bi_owner`) used by `python -m backend.db.migrate` and, when
    # DB_MIGRATE_ON_STARTUP=apply, by the API at startup. Empty: falls back to DATABASE_URL.
    DATABASE_MIGRATION_URL: str = ""
    # "verify" (default): refuse to start while migrations are pending or were edited.
    # "apply": apply pending migrations at startup first (local development, docker compose).
    DB_MIGRATE_ON_STARTUP: Literal["verify", "apply"] = "verify"
    # Escape hatch for the runtime-role guard (superuser, BYPASSRLS or schema owner). Row-level
    # security does not apply to such roles, so never enable it outside throw-away setups.
    DB_ALLOW_PRIVILEGED_RUNTIME_ROLE: bool = False

    # LLM provider: "mistral" (default) or "anthropic".
    LLM_PROVIDER: str = "mistral"
    LLM_MODEL: str = "mistral-large-latest"
    LLM_TEMPERATURE: float = 0.0
    LLM_TIMEOUT_SECONDS: int = 60
    MISTRAL_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    AGENT_RECURSION_LIMIT: int = 25
    # Hard limits for agent tool queries (read-only transaction, per-statement timeout, row cap).
    AGENT_TOOL_STATEMENT_TIMEOUT_MS: int = 5000
    AGENT_TOOL_MAX_ROWS: int = 5000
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
    # Server on which `run` creates its throw-away database: the role needs CREATEDB and must be
    # allowed to create the `vector` extension (a superuser in local development).
    # Empty: DATABASE_MIGRATION_URL, then DATABASE_URL.
    EVAL_DATABASE_URL: str = ""
    EVAL_TOP_K: int = 5
    # Minimum share of an expected quote a retrieved chunk must contain to count as a hit
    # (quotes can straddle chunk boundaries, so an exact substring match is too strict).
    EVAL_QUOTE_MATCH_THRESHOLD: float = 0.6

    # Authentication (OIDC). Disabled by default so local dev and tests need no identity provider.
    AUTH_ENABLED: bool = False
    # Issuer URL exactly as it appears in the token `iss` claim, e.g.
    # Keycloak: https://sso.example.com/realms/<realm>
    # Entra ID: https://login.microsoftonline.com/<tenant-id>/v2.0
    OIDC_ISSUER_URL: str = ""
    # Accepted `aud` values (comma-separated list or JSON array). At least one is required.
    OIDC_AUDIENCE: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Client ID of the API / SPA registration. Used to read Keycloak client roles.
    OIDC_CLIENT_ID: str = ""
    # Optional JWKS URL override. When empty it is discovered from
    # <OIDC_ISSUER_URL>/.well-known/openid-configuration.
    OIDC_JWKS_URL: str = ""
    OIDC_ALGORITHMS: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["RS256"])
    OIDC_JWKS_CACHE_SECONDS: int = 3600
    OIDC_HTTP_TIMEOUT_SECONDS: int = 5
    OIDC_LEEWAY_SECONDS: int = 30
    # Dotted claim paths. When OIDC_ROLES_CLAIM is empty, roles are collected from `roles`
    # (Entra ID app roles), `realm_access.roles` and `resource_access.<OIDC_CLIENT_ID>.roles`
    # (Keycloak).
    OIDC_ROLES_CLAIM: str = ""
    OIDC_GROUPS_CLAIM: str = "groups"
    # When empty, the first present claim among `tid`, `tenant_id`, `tenant`, `org_id`,
    # `organization` is used.
    OIDC_TENANT_CLAIM: str = ""

    # Fixed identity returned when AUTH_ENABLED is false.
    AUTH_DEV_USER_SUB: str = "dev-user"
    AUTH_DEV_USER_EMAIL: str = "dev@localhost"
    AUTH_DEV_USER_NAME: str = "Local Developer"

    @property
    def migration_database_url(self) -> str:
        """Connection string used to run migrations (owner role)."""
        return self.DATABASE_MIGRATION_URL or self.DATABASE_URL

    @field_validator("DB_MIGRATE_ON_STARTUP", mode="before")
    @classmethod
    def _normalize_migrate_mode(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("CORS_ORIGINS", "OIDC_AUDIENCE", "OIDC_ALGORITHMS", mode="before")
    @classmethod
    def _parse_str_list(cls, value: object) -> list[str] | object:
        """Accept a JSON array or a comma-separated string for list settings."""
        if isinstance(value, str):
            candidate = value.strip()
            if not candidate:
                return []
            if candidate.startswith("["):
                loaded = json.loads(candidate)
                if not isinstance(loaded, list):
                    msg = "List settings given as JSON must be arrays."
                    raise ValueError(msg)
                return [str(item).strip() for item in loaded if str(item).strip()]
            return [item.strip() for item in candidate.split(",") if item.strip()]
        return value

    @field_validator("LLM_PROVIDER", mode="before")
    @classmethod
    def _normalize_provider(cls, value: object) -> object:
        """Normalize provider names so `Mistral` and `mistral` are equivalent."""
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check_auth_settings(self) -> Settings:
        """Fail fast when authentication is enabled without an issuer or audience."""
        if self.AUTH_ENABLED:
            missing = [
                name
                for name, value in (
                    ("OIDC_ISSUER_URL", self.OIDC_ISSUER_URL),
                    ("OIDC_AUDIENCE", self.OIDC_AUDIENCE),
                )
                if not value
            ]
            if missing:
                msg = f"AUTH_ENABLED=true requires: {', '.join(missing)}."
                raise ValueError(msg)
        return self


settings = Settings()
