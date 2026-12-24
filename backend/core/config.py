"""Centralized application settings for the Building Intelligence backend."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from backend.core.embedding_constants import DEFAULT_EMBEDDING_MODEL
from backend.core.paths import DATA_DIR, EVAL_DATA_DIR, REPO_ROOT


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

    # Deployment environment. `dev` and `test` (automated test suite) are permissive; any other
    # value (`staging`, `prod`) turns on the startup security guard in backend/core/startup_checks.py.
    ENVIRONMENT: Literal["dev", "test", "staging", "prod"] = "dev"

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
    # Chunks returned by one vector search (agent tool and grounded fallback); in answer provenance.
    AGENT_RETRIEVAL_TOP_K: int = Field(default=8, ge=1, le=100)
    # Answer policy (backend/rag/answer_policy.py, docs/architecture.md "Answer policy").
    # Cosine distance above which a retrieved chunk does not count as evidence; when no chunk is
    # at or below it (and no structured tool returned data) the assistant abstains without asking
    # the LLM for an answer. 2.0 (the cosine maximum) disables the relevance gate.
    ANSWER_ABSTAIN_MAX_DISTANCE: float = Field(default=0.8, ge=0.0, le=2.0)
    # Flag numbers in an answer that appear in none of its cited sources (deterministic heuristic).
    ANSWER_NUMBER_CHECK: bool = True
    # Optional second LLM call grading whether the sources support the answer. Advisory only: its
    # verdict is recorded in provenance and never changes the answer status. Off by default.
    ANSWER_LLM_SUPPORT_CHECK: bool = False
    EMBEDDING_MODEL: str = DEFAULT_EMBEDDING_MODEL
    EMBEDDING_BATCH_SIZE: int = 32
    # pgvector HNSW settings applied (transaction-local) to every similarity search. The global
    # HNSW index is filtered by tenant (RLS) and project after the scan; iterative scans keep
    # scanning until the requested number of rows is found, so small tenants keep their recall
    # (ADR 0001, "Vector search under RLS"). Needs pgvector >= 0.8.
    VECTOR_HNSW_ITERATIVE_SCAN: Literal["off", "relaxed_order", "strict_order"] = "relaxed_order"
    VECTOR_HNSW_EF_SEARCH: int = 100
    VECTOR_HNSW_MAX_SCAN_TUPLES: int = 20000
    PIPELINE_TIMEOUT_SECONDS: int = 60

    OCR_QUALITY_THRESHOLD: float = 0.6
    OCR_DPI: int = 300
    OCR_LANG: str = "eng+fra"

    CHUNK_SIZE: int = 800
    CHUNK_OVERLAP: int = 120

    # CORS. The SPA authenticates with a bearer header, not cookies, so credentials stay off,
    # except on /api/v1/auth/* when LOCAL_AUTH_ENABLED (refresh cookie; backend/api/middleware.py).
    # A wildcard origin is rejected when credentials are allowed (and in staging/prod).
    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )
    CORS_ALLOW_CREDENTIALS: bool = False
    CORS_ALLOW_METHODS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["GET", "POST", "PATCH", "DELETE", "OPTIONS"]
    )
    CORS_ALLOW_HEADERS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["Authorization", "Content-Type", "X-Request-ID", "X-Tenant", "X-Requested-With"]
    )
    CORS_EXPOSE_HEADERS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["Content-Disposition", "X-Request-ID", "Retry-After", "X-Next-Cursor", "Link"]
    )
    CORS_MAX_AGE_SECONDS: int = 600

    # Security headers. Enable HSTS only when the API is served over HTTPS (directly or behind a
    # TLS-terminating proxy): browsers then refuse plain HTTP for HSTS_MAX_AGE_SECONDS.
    HSTS_ENABLED: bool = False
    HSTS_MAX_AGE_SECONDS: int = 31_536_000
    HSTS_INCLUDE_SUBDOMAINS: bool = True
    # Interactive API docs (/docs, /redoc, /openapi.json). Defaults to on in dev/test only.
    API_DOCS_ENABLED: bool | None = None

    # Request limits. JSON bodies are capped at MAX_REQUEST_BODY_BYTES; file uploads at
    # MAX_UPLOAD_SIZE_MB (plus a small multipart overhead).
    MAX_REQUEST_BODY_BYTES: int = 1_048_576
    MAX_UPLOAD_SIZE_MB: int = 100
    UPLOAD_CHUNK_SIZE_BYTES: int = 1_048_576
    ALLOWED_UPLOAD_EXTENSIONS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [".pdf", ".ifc"]
    )
    # Licensed corpora (norms documents): accepted upload types, same size cap as project files.
    CORPUS_UPLOAD_EXTENSIONS: Annotated[list[str], NoDecode] = Field(default_factory=lambda: [".pdf"])
    MAX_FILENAME_LENGTH: int = 200
    # Emission-factor CSV imports (carbon module): size cap and factor rows per import.
    EMISSION_FACTOR_CSV_MAX_MB: int = Field(default=10, ge=1, le=100)
    EMISSION_FACTOR_CSV_MAX_ROWS: int = Field(default=50_000, ge=1, le=500_000)
    # Malware scanning of uploads, before a file is accepted for ingestion (docs/security.md).
    # `none`: no scan. `clamav`: stream the file to clamd (INSTREAM over TCP); infected files are
    # refused with 422 and an audit event.
    UPLOAD_SCAN: Literal["none", "clamav"] = "none"
    CLAMAV_HOST: str = "localhost"
    CLAMAV_PORT: int = 3310
    # Connect / read timeout of one scan (large files take a few seconds).
    CLAMAV_TIMEOUT_SECONDS: float = 60.0
    # When the scanner cannot answer (down, timeout, clamd error such as its StreamMaxLength):
    # `auto` rejects in staging/prod and accepts in dev/test, `reject` always answers 503,
    # `accept` stores the file unscanned (logged and audited; refused in staging/prod).
    UPLOAD_SCAN_ON_ERROR: Literal["auto", "reject", "accept"] = "auto"

    # Sandboxed parsing: PDF/IFC connectors run in a child process with resource limits, so a
    # malicious or huge file cannot take down the API worker. The wall-clock limit is
    # PIPELINE_TIMEOUT_SECONDS.
    PARSER_SANDBOX_ENABLED: bool = True
    # CPU seconds (RLIMIT_CPU), address space in MB (RLIMIT_AS, Linux only; 0: no limit), and the
    # size of any file the parser writes, e.g. OCR temporary images (RLIMIT_FSIZE).
    PARSER_SANDBOX_CPU_SECONDS: int = 600
    PARSER_SANDBOX_MEMORY_MB: int = 3072
    PARSER_SANDBOX_MAX_FILE_WRITE_MB: int = 512
    # Largest result (JSON chunks) accepted from the parser process.
    PARSER_SANDBOX_MAX_OUTPUT_MB: int = 256
    # Root of stored files. Layout: <STORAGE_ROOT>/tenants/<tenant id>/projects/<project id>/
    # files/<file id>_<name>; the database stores the path relative to this root (`storage_key`).
    STORAGE_ROOT: Path = DATA_DIR
    CHAT_QUESTION_MAX_CHARS: int = 4000
    # Wall-clock limit for one chat answer (agent + LLM); the request returns 504 past it.
    CHAT_TIMEOUT_SECONDS: int = 180

    # Keyset pagination of the /api/v1 list endpoints (`limit` and `cursor` query parameters;
    # the next page's cursor comes back in the X-Next-Cursor and Link headers). A `limit` above
    # the maximum is refused with 422. See README.md, "API > Pagination".
    PAGINATION_DEFAULT_LIMIT: int = Field(default=100, ge=1)
    PAGINATION_MAX_LIMIT: int = Field(default=500, ge=1)

    # Rate limiting (token bucket per user `sub`, or per client IP when auth is off).
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_CHAT_PER_MINUTE: int = 20
    RATE_LIMIT_UPLOAD_PER_MINUTE: int = 30
    # Bucket store. `memory`: per worker process (N workers/replicas multiply the limit; reset on
    # restart). `redis`: shared by every process through REDIS_URL (atomic Lua script).
    RATE_LIMIT_STORE: Literal["memory", "redis"] = "memory"
    # e.g. redis://:<password>@redis:6379/0, or rediss:// for TLS. Required with the redis store.
    REDIS_URL: str = ""
    RATE_LIMIT_REDIS_PREFIX: str = "bi:ratelimit:"
    # Socket connect/read timeout of every Redis call.
    RATE_LIMIT_REDIS_TIMEOUT_SECONDS: float = 0.25
    # After a Redis error Redis is skipped for this long; also the Retry-After when failing closed.
    RATE_LIMIT_REDIS_RETRY_SECONDS: int = 5
    # What a limiter does when Redis cannot answer: `open` (allow, log a warning), `closed` (429),
    # or `auto`: closed for the auth endpoints in staging/prod, open everywhere else.
    RATE_LIMIT_ON_STORE_ERROR: Literal["auto", "open", "closed"] = "auto"
    # Number of API processes serving traffic (replicas x uvicorn workers). In staging/prod a value
    # above 1 with RATE_LIMIT_STORE=memory stops startup (every limit would be multiplied).
    API_INSTANCES: int = 1
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    LOG_LEVEL: str = "INFO"
    # "text" (human-readable) or "json" (one object per line). Both carry the request id and
    # mask bearer tokens, JWTs, API keys and database passwords.
    LOG_FORMAT: Literal["text", "json"] = "text"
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

    # Fixed identity returned when AUTH_ENABLED is false (refused unless ENVIRONMENT is dev/test).
    AUTH_DEV_USER_SUB: str = "dev-user"
    AUTH_DEV_USER_EMAIL: str = "dev@localhost"
    AUTH_DEV_USER_NAME: str = "Local Developer"
    # Tenant (slug) of the development user. `default` is created by migration core/0003; another
    # slug is created at startup when DB_MIGRATE_ON_STARTUP=apply, otherwise it must exist
    # (`python -m backend.tenants create`).
    AUTH_DEV_TENANT: str = "default"
    # Roles of the development user (its `roles` claim). The strongest tenant role among them
    # (`tenant_admin` > `auditor` > `member`) becomes the dev user's tenant role on every request;
    # anything else (or nothing) means `member`. The dev user may always create projects (except
    # as auditor). Development mode only: real tokens get tenant roles from tenant_role_mappings.
    AUTH_DEV_ROLES: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["tenant_admin"])

    # Role-based access control (ADR 0002). `enforce`: denied requests get 403 (404 for projects
    # the user cannot see). `log`: decisions are computed and denials logged/audited, but the
    # request proceeds (rollout aid). `off`: no permission checks (tenant isolation still
    # applies). Staging and prod refuse to start with anything but `enforce`.
    AUTH_ENFORCEMENT: Literal["off", "log", "enforce"] = "enforce"

    # Local password accounts (docs/authentication.md#local-accounts). Needs AUTH_ENABLED=true;
    # works with or without OIDC. The backend then issues its own access tokens (JWT) and
    # validates them next to the OIDC issuer's (exact issuer allow-list).
    LOCAL_AUTH_ENABLED: bool = False
    # `iss` of local tokens: the API's public base URL (https in staging/prod). Must differ from
    # OIDC_ISSUER_URL. Changing it invalidates the access tokens in flight (not the sessions).
    LOCAL_AUTH_ISSUER: str = "http://localhost:8000"
    LOCAL_AUTH_AUDIENCE: str = "building-intelligence-api"
    # Signing key: an Ed25519 (EdDSA, recommended) or RSA >= 2048 bits (RS256) private key in PEM,
    # from a file (preferred: a mounted secret) or inline. Without either, dev/test use an
    # ephemeral key (tokens die with the process); staging/prod refuse to start.
    LOCAL_AUTH_SIGNING_KEY_FILE: str = ""
    LOCAL_AUTH_SIGNING_KEY: str = ""
    # Key rotation: PEM files (public or private keys) of previous signing keys. They are still
    # published in /.well-known/jwks.json and accepted until removed (keep them at least
    # LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS after switching the signing key).
    LOCAL_AUTH_VERIFICATION_KEY_FILES: Annotated[list[str], NoDecode] = Field(default_factory=list)
    LOCAL_AUTH_ACCESS_TOKEN_TTL_SECONDS: int = 600
    # Refresh tokens rotate on every use; each one lives LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS
    # (idle timeout) and a session (token family) at most LOCAL_AUTH_SESSION_MAX_SECONDS.
    LOCAL_AUTH_REFRESH_TOKEN_TTL_SECONDS: int = 1_209_600
    LOCAL_AUTH_SESSION_MAX_SECONDS: int = 2_592_000
    # The refresh token travels in an HttpOnly, SameSite=Strict cookie scoped to /api/v1/auth.
    # `Secure` may only be turned off for plain-http development hosts other than localhost.
    LOCAL_AUTH_REFRESH_COOKIE_SECURE: bool = True
    # Non-browser clients may ask for the refresh token in the JSON body instead of the cookie
    # (`"token_delivery": "body"` at login, `refresh_token` in refresh/logout bodies).
    LOCAL_AUTH_ALLOW_BODY_REFRESH_TOKEN: bool = False
    # Password policy (NIST SP 800-63B: length over composition rules).
    LOCAL_AUTH_PASSWORD_MIN_LENGTH: int = 12
    LOCAL_AUTH_PASSWORD_MAX_LENGTH: int = 128
    # Reject passwords found in public breaches (Have I Been Pwned range API, k-anonymity: only
    # the first 5 hex chars of the SHA-1 leave the server). Fails open when unreachable.
    LOCAL_AUTH_BREACHED_PASSWORD_CHECK: bool = False
    LOCAL_AUTH_BREACHED_PASSWORD_API_URL: str = "https://api.pwnedpasswords.com/range/"
    # argon2id parameters (argon2-cffi defaults, RFC 9106 "low memory" profile). Existing hashes
    # are upgraded at the next successful login when these change.
    LOCAL_AUTH_ARGON2_TIME_COST: int = 3
    LOCAL_AUTH_ARGON2_MEMORY_KIB: int = 65_536
    LOCAL_AUTH_ARGON2_PARALLELISM: int = 4
    # Every LOCAL_AUTH_LOCKOUT_THRESHOLD consecutive failures lock the account for
    # LOCAL_AUTH_LOCKOUT_SECONDS (0 disables the lockout; rate limits still apply).
    LOCAL_AUTH_LOCKOUT_THRESHOLD: int = 5
    LOCAL_AUTH_LOCKOUT_SECONDS: int = 900
    LOCAL_AUTH_INVITATION_TTL_SECONDS: int = 604_800
    LOCAL_AUTH_RESET_TOKEN_TTL_SECONDS: int = 1_800
    # How invitation and password-reset links (and security notices) are delivered: `smtp`
    # emails them (SMTP_* below), `console` writes them to the server's stderr (development
    # only; refused in staging/prod), `none` drops them (explicitly disabled).
    LOCAL_AUTH_NOTIFIER: Literal["console", "smtp", "none"] = "console"
    # SMTP relay for LOCAL_AUTH_NOTIFIER=smtp (stdlib smtplib). SMTP_TLS: `starttls` (port 587),
    # `ssl` (implicit TLS, port 465) or `none` (plain, local relays in development only).
    # The server certificate is always verified against the system trust store.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    SMTP_TLS: Literal["starttls", "ssl", "none"] = "starttls"
    SMTP_TIMEOUT_SECONDS: int = 10
    # Base URL of the SPA, used to build the links (`<base>/auth/accept-invitation#token=...`).
    LOCAL_AUTH_LINK_BASE_URL: str = "http://localhost:5173"
    # MFA for local accounts (TOTP, RFC 6238; docs/authentication.md#mfa-for-local-accounts),
    # always available to local accounts; a tenant may require it (tenant security policy).
    # AES-256-GCM key encrypting the TOTP secrets at rest: 32 random bytes, base64 (url-safe or
    # standard), from a file (preferred: a mounted secret) or inline. Required in staging/prod;
    # dev/test use an ephemeral key (enrolled factors stop working at restart: use recovery codes).
    LOCAL_AUTH_MFA_ENCRYPTION_KEY_FILE: str = ""
    LOCAL_AUTH_MFA_ENCRYPTION_KEY: str = ""
    # Key rotation: previous keys (base64, comma-separated), still accepted for decryption; a
    # secret is re-encrypted with the current key at its next successful use.
    LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # `issuer` shown by authenticator apps (otpauth URI).
    LOCAL_AUTH_MFA_ISSUER_NAME: str = "Building Intelligence"
    # Lifetime of the token between the password step and the second factor, and the number of
    # codes it accepts before it is spent.
    LOCAL_AUTH_MFA_CHALLENGE_TTL_SECONDS: int = 300
    LOCAL_AUTH_MFA_CHALLENGE_MAX_ATTEMPTS: int = 5
    # Accepted clock drift, in 30-second steps on each side of the current one.
    LOCAL_AUTH_MFA_TOTP_VALID_WINDOW: int = 1
    LOCAL_AUTH_MFA_RECOVERY_CODE_COUNT: int = 10
    # WebAuthn / passkeys, an additional second factor once TOTP is set up (docs/authentication.md).
    # RP ID: the registrable domain the passkeys are bound to (default: the host of
    # LOCAL_AUTH_LINK_BASE_URL); origins: the SPA origins allowed in the ceremonies (default: the
    # origin of LOCAL_AUTH_LINK_BASE_URL). Changing the RP ID orphans every registered passkey.
    LOCAL_AUTH_WEBAUTHN_ENABLED: bool = True
    LOCAL_AUTH_WEBAUTHN_RP_ID: str = ""
    LOCAL_AUTH_WEBAUTHN_ORIGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)
    LOCAL_AUTH_WEBAUTHN_TIMEOUT_SECONDS: int = 300
    # Rate limits of the unauthenticated auth endpoints (per client IP, and per IP + email for
    # login and password-reset requests).
    RATE_LIMIT_AUTH_PER_IP_PER_MINUTE: int = 30
    RATE_LIMIT_LOGIN_PER_MINUTE: int = 5
    # Housekeeping (backend/core/auth_housekeeping.py): expired or revoked sessions, used reset
    # tokens and finished invitations are deleted AUTH_PURGE_RETENTION_DAYS after they ended.
    # AUTH_PURGE_INTERVAL_SECONDS > 0 runs the purge periodically inside the API (an advisory
    # lock keeps replicas from running it concurrently); 0 leaves it to
    # `python -m backend.auth_maintenance purge` (cron).
    AUTH_PURGE_INTERVAL_SECONDS: int = 0
    AUTH_PURGE_RETENTION_DAYS: int = 7
    # Audit log retention (backend/core/audit_retention.py, migration core/0016). Each tenant
    # keeps its audit events AUDIT_RETENTION_DEFAULT_DAYS unless a tenant admin sets another
    # value within [AUDIT_RETENTION_MIN_DAYS, AUDIT_RETENTION_MAX_DAYS] (the database refuses
    # less than 7 days whatever the settings). AUDIT_PURGE_INTERVAL_SECONDS > 0 (off by default: purging deletes history) runs the purge
    # periodically inside the API (advisory lock: one replica at a time); 0 leaves it to
    # `python -m backend.audit_maintenance purge` (cron).
    AUDIT_RETENTION_DEFAULT_DAYS: int = 365
    AUDIT_RETENTION_MIN_DAYS: int = 30
    AUDIT_RETENTION_MAX_DAYS: int = 3650
    AUDIT_PURGE_INTERVAL_SECONDS: int = 0
    # "New sign-in" security email (`security_notice`) when a local session opens after the
    # password (+ second factor) step: `new_client` only when no other session of the user came
    # from the same User-Agent and IP prefix (not for the very first session), `always` at every
    # sign-in, `off` never. Sent in the background: a delivery failure never blocks the sign-in.
    LOCAL_AUTH_SIGNIN_NOTICE: Literal["new_client", "always", "off"] = "new_client"
    # Email retry queue (backend/core/email_queue.py): an email the SMTP relay refused or could
    # not take is stored encrypted and retried up to EMAIL_RETRY_MAX_ATTEMPTS times (0 disables
    # the queue), first after EMAIL_RETRY_BASE_SECONDS, then doubling up to
    # EMAIL_RETRY_MAX_DELAY_SECONDS. A queued email expires with its link, and at the latest
    # EMAIL_RETRY_MAX_AGE_SECONDS after the first failure. The periodic housekeeping retries every
    # EMAIL_RETRY_INTERVAL_SECONDS (when AUTH_PURGE_INTERVAL_SECONDS > 0); otherwise schedule
    # `python -m backend.auth_maintenance retry-emails`.
    EMAIL_RETRY_MAX_ATTEMPTS: int = 5
    EMAIL_RETRY_BASE_SECONDS: int = 60
    EMAIL_RETRY_MAX_DELAY_SECONDS: int = 3_600
    EMAIL_RETRY_MAX_AGE_SECONDS: int = 86_400
    EMAIL_RETRY_INTERVAL_SECONDS: int = 60

    @property
    def migration_database_url(self) -> str:
        """Connection string used to run migrations (owner role)."""
        return self.DATABASE_MIGRATION_URL or self.DATABASE_URL

    @field_validator(
        "DB_MIGRATE_ON_STARTUP",
        "AUTH_ENFORCEMENT",
        "RATE_LIMIT_STORE",
        "RATE_LIMIT_ON_STORE_ERROR",
        "LOCAL_AUTH_NOTIFIER",
        "LOCAL_AUTH_SIGNIN_NOTICE",
        "SMTP_TLS",
        "UPLOAD_SCAN",
        "UPLOAD_SCAN_ON_ERROR",
        mode="before",
    )
    @classmethod
    def _normalize_migrate_mode(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator(
        "CORS_ORIGINS",
        "CORS_ALLOW_METHODS",
        "CORS_ALLOW_HEADERS",
        "CORS_EXPOSE_HEADERS",
        "ALLOWED_UPLOAD_EXTENSIONS",
        "CORPUS_UPLOAD_EXTENSIONS",
        "OIDC_AUDIENCE",
        "OIDC_ALGORITHMS",
        "AUTH_DEV_ROLES",
        "LOCAL_AUTH_VERIFICATION_KEY_FILES",
        "LOCAL_AUTH_MFA_PREVIOUS_ENCRYPTION_KEYS",
        "LOCAL_AUTH_WEBAUTHN_ORIGINS",
        mode="before",
    )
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

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def _normalize_environment(cls, value: object) -> object:
        """Accept common spellings (`Production`, `development`)."""
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        aliases = {"development": "dev", "local": "dev", "production": "prod", "stage": "staging"}
        return aliases.get(normalized, normalized)

    @field_validator("ALLOWED_UPLOAD_EXTENSIONS", "CORPUS_UPLOAD_EXTENSIONS")
    @classmethod
    def _normalize_extensions(cls, value: list[str]) -> list[str]:
        """Store extensions lower-case with a leading dot."""
        return [item.lower() if item.startswith(".") else f".{item.lower()}" for item in value]

    @property
    def is_strict_environment(self) -> bool:
        """True for deployed environments (`staging`, `prod`) where the security guard applies."""
        return self.ENVIRONMENT not in {"dev", "test"}

    @property
    def api_docs_enabled(self) -> bool:
        """Whether /docs, /redoc and /openapi.json are served."""
        if self.API_DOCS_ENABLED is not None:
            return self.API_DOCS_ENABLED
        return not self.is_strict_environment

    @property
    def max_upload_size_bytes(self) -> int:
        return self.MAX_UPLOAD_SIZE_MB * 1024 * 1024

    @property
    def emission_factor_csv_max_bytes(self) -> int:
        return self.EMISSION_FACTOR_CSV_MAX_MB * 1024 * 1024

    @property
    def upload_scan_fail_closed(self) -> bool:
        """Whether an upload is refused when the malware scanner cannot answer."""
        if self.UPLOAD_SCAN_ON_ERROR == "auto":
            return self.is_strict_environment
        return self.UPLOAD_SCAN_ON_ERROR == "reject"

    @model_validator(mode="after")
    def _check_upload_hardening_settings(self) -> Settings:
        """Scanner port/timeout and sandbox limits must be usable values."""
        if not 0 < self.CLAMAV_PORT < 65536 or self.CLAMAV_TIMEOUT_SECONDS <= 0:
            raise ValueError("CLAMAV_PORT must be a TCP port and CLAMAV_TIMEOUT_SECONDS positive.")
        if self.UPLOAD_SCAN == "clamav" and not self.CLAMAV_HOST.strip():
            raise ValueError("UPLOAD_SCAN=clamav requires CLAMAV_HOST.")
        if min(self.PARSER_SANDBOX_CPU_SECONDS, self.PARSER_SANDBOX_MAX_FILE_WRITE_MB) < 1:
            raise ValueError("PARSER_SANDBOX_CPU_SECONDS and PARSER_SANDBOX_MAX_FILE_WRITE_MB must be >= 1.")
        if self.PARSER_SANDBOX_MEMORY_MB < 0 or self.PARSER_SANDBOX_MAX_OUTPUT_MB < 1:
            raise ValueError("PARSER_SANDBOX_MEMORY_MB must be >= 0 and PARSER_SANDBOX_MAX_OUTPUT_MB >= 1.")
        return self

    @model_validator(mode="after")
    def _check_cors_settings(self) -> Settings:
        """A wildcard origin must never be combined with credentials."""
        if "*" in self.CORS_ORIGINS and self.CORS_ALLOW_CREDENTIALS:
            msg = "CORS_ORIGINS='*' cannot be combined with CORS_ALLOW_CREDENTIALS=true."
            raise ValueError(msg)
        if "*" in self.CORS_ORIGINS and self.LOCAL_AUTH_ENABLED:
            # /api/v1/auth always allows credentials (the refresh cookie) when local auth is on.
            msg = "CORS_ORIGINS='*' cannot be combined with LOCAL_AUTH_ENABLED=true."
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_pagination_settings(self) -> Settings:
        if self.PAGINATION_DEFAULT_LIMIT > self.PAGINATION_MAX_LIMIT:
            raise ValueError("PAGINATION_DEFAULT_LIMIT cannot exceed PAGINATION_MAX_LIMIT.")
        return self

    @model_validator(mode="after")
    def _check_auth_settings(self) -> Settings:
        """Fail fast when authentication is enabled without a usable token issuer.

        AUTH_ENABLED needs OIDC (issuer and audience), local accounts, or both. Local accounts
        need AUTH_ENABLED and an issuer distinct from the OIDC one.
        """
        if self.LOCAL_AUTH_ENABLED:
            if not self.AUTH_ENABLED:
                raise ValueError("LOCAL_AUTH_ENABLED=true requires AUTH_ENABLED=true.")
            if not self.LOCAL_AUTH_ISSUER.strip() or not self.LOCAL_AUTH_AUDIENCE.strip():
                raise ValueError("LOCAL_AUTH_ENABLED=true requires LOCAL_AUTH_ISSUER and LOCAL_AUTH_AUDIENCE.")
            if self.LOCAL_AUTH_ISSUER == self.OIDC_ISSUER_URL:
                raise ValueError("LOCAL_AUTH_ISSUER must differ from OIDC_ISSUER_URL.")
        if self.AUTH_ENABLED and (self.OIDC_ISSUER_URL or self.OIDC_AUDIENCE or not self.LOCAL_AUTH_ENABLED):
            missing = [
                name
                for name, value in (
                    ("OIDC_ISSUER_URL", self.OIDC_ISSUER_URL),
                    ("OIDC_AUDIENCE", self.OIDC_AUDIENCE),
                )
                if not value
            ]
            if missing:
                msg = f"AUTH_ENABLED=true requires: {', '.join(missing)} (or LOCAL_AUTH_ENABLED=true alone)."
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_rate_limit_settings(self) -> Settings:
        """A Redis store needs a URL; counts and timeouts must be positive."""
        if self.RATE_LIMIT_STORE == "redis" and not self.REDIS_URL.strip():
            raise ValueError("RATE_LIMIT_STORE=redis requires REDIS_URL.")
        if self.RATE_LIMIT_REDIS_TIMEOUT_SECONDS <= 0 or self.RATE_LIMIT_REDIS_RETRY_SECONDS <= 0:
            msg = "RATE_LIMIT_REDIS_TIMEOUT_SECONDS and RATE_LIMIT_REDIS_RETRY_SECONDS must be positive."
            raise ValueError(msg)
        if self.API_INSTANCES < 1:
            raise ValueError("API_INSTANCES must be at least 1.")
        return self

    @model_validator(mode="after")
    def _check_notifier_settings(self) -> Settings:
        """The SMTP notifier needs a relay and a sender address."""
        if self.LOCAL_AUTH_NOTIFIER == "smtp":
            missing = [name for name in ("SMTP_HOST", "SMTP_FROM") if not str(getattr(self, name)).strip()]
            if missing:
                raise ValueError(f"LOCAL_AUTH_NOTIFIER=smtp requires: {', '.join(missing)}.")
        return self

    @model_validator(mode="after")
    def _check_housekeeping_settings(self) -> Settings:
        """Purge interval and retention are non-negative."""
        if self.AUTH_PURGE_INTERVAL_SECONDS < 0 or self.AUTH_PURGE_RETENTION_DAYS < 0:
            raise ValueError("AUTH_PURGE_INTERVAL_SECONDS and AUTH_PURGE_RETENTION_DAYS must be >= 0.")
        if self.EMAIL_RETRY_MAX_ATTEMPTS < 0 or min(
            self.EMAIL_RETRY_BASE_SECONDS,
            self.EMAIL_RETRY_MAX_DELAY_SECONDS,
            self.EMAIL_RETRY_MAX_AGE_SECONDS,
            self.EMAIL_RETRY_INTERVAL_SECONDS,
        ) < 1:
            raise ValueError("EMAIL_RETRY_MAX_ATTEMPTS must be >= 0 and the other EMAIL_RETRY_* settings >= 1.")
        return self

    @model_validator(mode="after")
    def _check_audit_retention_settings(self) -> Settings:
        """7 <= AUDIT_RETENTION_MIN_DAYS <= AUDIT_RETENTION_DEFAULT_DAYS <= AUDIT_RETENTION_MAX_DAYS <= 36500."""
        if not (
            7 <= self.AUDIT_RETENTION_MIN_DAYS <= self.AUDIT_RETENTION_DEFAULT_DAYS
            <= self.AUDIT_RETENTION_MAX_DAYS <= 36_500
        ):
            raise ValueError(
                "Audit retention must satisfy 7 <= AUDIT_RETENTION_MIN_DAYS <= AUDIT_RETENTION_DEFAULT_DAYS "
                "<= AUDIT_RETENTION_MAX_DAYS <= 36500."
            )
        if self.AUDIT_PURGE_INTERVAL_SECONDS < 0:
            raise ValueError("AUDIT_PURGE_INTERVAL_SECONDS must be >= 0.")
        return self

    @property
    def oidc_enabled(self) -> bool:
        """Whether tokens of the external OIDC issuer are accepted."""
        return self.AUTH_ENABLED and bool(self.OIDC_ISSUER_URL)

    @property
    def local_auth_enabled(self) -> bool:
        """Whether local password accounts (and the backend-issued tokens) are on."""
        return self.AUTH_ENABLED and self.LOCAL_AUTH_ENABLED

settings = Settings()
