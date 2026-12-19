"""Shared pytest fixtures.

Database tests run against a real PostgreSQL + pgvector server. Each test gets its own
throw-away database, created on the server pointed to by `TEST_DATABASE_URL` (environment
variable or `.env`; defaults to `DATABASE_URL`). That URL must be a superuser: the fixtures
create one owner role and one NOSUPERUSER NOBYPASSRLS app role per test session
(`bi_test_<random>_owner` / `_app`, dropped at the end of the session), provision them in each
test database with `backend/db/roles.sql`, run the migrations as the owner and point
`settings.DATABASE_URL` to the app role, as in production. Tests needing a database are
skipped when no server is reachable, unless `REQUIRE_TEST_DATABASE=1` (CI), which fails them.

Outside those fixtures `settings.DATABASE_URL` points to an unreachable address, so no test can
touch the developer's real database by accident, and `settings.STORAGE_ROOT` is a per-test
temporary directory.

Row-level security is on: helpers must run inside `tenant_tx`, or use `tenant_connection`
(a connection with the `default` tenant set for the whole session, test-only convenience).
Seeding contexts (`default_tenant`, `two_tenants`, `tenant_connection`) see every project of
their tenant (`all_projects`); project-membership RLS applies to user contexts.

Start one locally with:  docker compose up -d db
"""

from __future__ import annotations

import json
import os
import time
import uuid
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from backend.core.config import settings
from backend.core.paths import REPO_ROOT
from backend.db.roles import RoleCredentials, provision_roles

# A small model keeps the test suite fast; production defaults to BAAI/bge-m3.
TEST_EMBEDDING_MODEL = os.getenv("TEST_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
# Captured before the session fixture replaces it: fallback server for TEST_DATABASE_URL.
_CONFIGURED_DATABASE_URL = settings.DATABASE_URL
# Any connection attempt outside the database fixtures fails fast (connection refused).
UNREACHABLE_DATABASE_URL = "postgresql://bi_no_test_database:unused@127.0.0.1:9/no_database_fixture"


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers (here rather than in an ini file: tests run from the repo root)."""
    config.addinivalue_line(
        "markers", "eval: QA evaluation harness tests (deselect with -m 'not eval'; DB tests skip without PostgreSQL)"
    )
    config.addinivalue_line(
        "markers", "llm_eval: answer evaluation calling a live LLM API (skipped unless RUN_LLM_EVAL=1)"
    )


@pytest.fixture(autouse=True, scope="session")
def _test_settings() -> Iterator[None]:
    """Pin settings that must not depend on the developer's local .env."""
    from backend.rag.embedder import load_model
    from backend.rag.llm import get_chat_model

    original = {
        "EMBEDDING_MODEL": settings.EMBEDDING_MODEL,
        "LLM_PROVIDER": settings.LLM_PROVIDER,
        "LLM_MODEL": settings.LLM_MODEL,
        "MISTRAL_API_KEY": settings.MISTRAL_API_KEY,
        "AUTH_ENABLED": settings.AUTH_ENABLED,
        "DB_MIGRATE_ON_STARTUP": settings.DB_MIGRATE_ON_STARTUP,
        "DB_ALLOW_PRIVILEGED_RUNTIME_ROLE": settings.DB_ALLOW_PRIVILEGED_RUNTIME_ROLE,
        "ENVIRONMENT": settings.ENVIRONMENT,
        "RATE_LIMIT_ENABLED": settings.RATE_LIMIT_ENABLED,
        "DATABASE_URL": settings.DATABASE_URL,
        "DATABASE_MIGRATION_URL": settings.DATABASE_MIGRATION_URL,
        "AUTH_DEV_TENANT": settings.AUTH_DEV_TENANT,
    }
    settings.EMBEDDING_MODEL = TEST_EMBEDDING_MODEL
    settings.LLM_PROVIDER = "mistral"
    settings.LLM_MODEL = "mistral-large-latest"
    settings.MISTRAL_API_KEY = settings.MISTRAL_API_KEY or "test-key"
    # Auth tests enable it explicitly; everything else runs as the fixed dev user.
    settings.AUTH_ENABLED = False
    # Database fixtures migrate explicitly; the app must only verify, as in production.
    settings.DB_MIGRATE_ON_STARTUP = "verify"
    settings.DB_ALLOW_PRIVILEGED_RUNTIME_ROLE = False
    settings.ENVIRONMENT = "test"
    # Rate-limit tests enable it explicitly.
    settings.RATE_LIMIT_ENABLED = False
    # Database fixtures point these to a throw-away database; nothing else may connect.
    settings.DATABASE_URL = UNREACHABLE_DATABASE_URL
    settings.DATABASE_MIGRATION_URL = UNREACHABLE_DATABASE_URL
    settings.AUTH_DEV_TENANT = "default"
    load_model.cache_clear()
    get_chat_model.cache_clear()
    try:
        yield
    finally:
        for key, value in original.items():
            setattr(settings, key, value)
        load_model.cache_clear()
        get_chat_model.cache_clear()


def _admin_conninfo() -> str:
    base = os.getenv("TEST_DATABASE_URL")
    if not base:
        from dotenv import dotenv_values

        base = dotenv_values(REPO_ROOT / ".env").get("TEST_DATABASE_URL") or _CONFIGURED_DATABASE_URL
    return make_conninfo(base, dbname="postgres")


@pytest.fixture(autouse=True)
def _isolated_storage_root(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stored files go to a per-test temporary directory, never to the repository's data/."""
    root = tmp_path_factory.mktemp("storage")
    monkeypatch.setattr(settings, "STORAGE_ROOT", root)
    return root


@dataclass(frozen=True)
class ThrowAwayDatabase:
    """A throw-away database with its owner (migrations) and app (runtime) connection strings."""

    name: str
    admin_url: str  # superuser, connected to this database
    owner_url: str
    app_url: str


@pytest.fixture(scope="session")
def db_test_roles() -> Iterator[tuple[RoleCredentials, RoleCredentials]]:
    """Owner and app login roles unique to this test session; dropped at session end.

    Roles are cluster-wide, hence the random prefix. They are created by `provision_roles`
    on first use and own nothing outside the per-test databases, which are dropped first.
    """
    prefix = f"bi_test_{uuid.uuid4().hex[:8]}"
    owner = RoleCredentials(f"{prefix}_owner", uuid.uuid4().hex)
    app = RoleCredentials(f"{prefix}_app", uuid.uuid4().hex)
    try:
        yield owner, app
    finally:
        try:
            with psycopg.connect(_admin_conninfo(), autocommit=True, connect_timeout=3) as admin:
                for role in (app, owner):
                    admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role.name)))
        except psycopg.Error as exc:  # pragma: no cover - only when the server went away
            warnings.warn(f"Could not drop test roles {owner.name}, {app.name}: {exc}", stacklevel=1)


def _role_url(admin_conninfo: str, db_name: str, role: RoleCredentials) -> str:
    params = conninfo_to_dict(admin_conninfo)
    params.update(dbname=db_name, user=role.name, password=role.password)
    return make_conninfo(**params)


@pytest.fixture()
def empty_database(
    monkeypatch: pytest.MonkeyPatch, db_test_roles: tuple[RoleCredentials, RoleCredentials]
) -> Iterator[ThrowAwayDatabase]:
    """Create an isolated database with provisioned roles but no migrations applied.

    `settings.DATABASE_URL` points to the app role, `settings.DATABASE_MIGRATION_URL` to the owner.
    """
    admin_conninfo = _admin_conninfo()
    db_name = f"bi_test_{uuid.uuid4().hex[:12]}"
    try:
        admin = psycopg.connect(admin_conninfo, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.getenv("REQUIRE_TEST_DATABASE") == "1":  # CI: a missing server must fail, not skip
            pytest.fail(f"PostgreSQL not reachable and REQUIRE_TEST_DATABASE=1 ({exc.__class__.__name__}).")
        pytest.skip(f"PostgreSQL not reachable for tests ({exc.__class__.__name__}).")

    with admin:
        if not admin.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            pytest.fail("TEST_DATABASE_URL (or DATABASE_URL) must use a superuser to create test databases and roles.")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

    owner, app = db_test_roles
    try:
        with psycopg.connect(make_conninfo(admin_conninfo, dbname=db_name), autocommit=True) as db_admin:
            provision_roles(db_admin, owner, app)
        database = ThrowAwayDatabase(
            name=db_name,
            admin_url=make_conninfo(admin_conninfo, dbname=db_name),
            owner_url=_role_url(admin_conninfo, db_name, owner),
            app_url=_role_url(admin_conninfo, db_name, app),
        )
        monkeypatch.setattr(settings, "DATABASE_URL", database.app_url)
        monkeypatch.setattr(settings, "DATABASE_MIGRATION_URL", database.owner_url)
        yield database
    finally:
        with psycopg.connect(admin_conninfo, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


@pytest.fixture()
def database_url(empty_database: ThrowAwayDatabase) -> str:
    """Isolated, migrated database; returns the app-role URL (also `settings.DATABASE_URL`)."""
    from backend.db.migrate import upgrade

    upgrade(empty_database.owner_url)
    return empty_database.app_url


@pytest.fixture()
def connection(database_url: str) -> Iterator[psycopg.Connection]:
    """Provide an app-role connection to an isolated, migrated database."""
    from backend.db.database import get_connection

    conn = get_connection(database_url)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def default_tenant(database_url: str):
    """TenantContext of the `default` tenant created by migration core/0003.

    Declared as a seeding job (`all_projects`): it sees every project, whatever the memberships
    (project RLS, migration 0015). Tests of membership rules build user contexts instead.
    """
    from backend.db.database import get_connection
    from backend.db.tenancy import DEFAULT_TENANT_SLUG, tenant_context_for_slug

    with get_connection(database_url) as conn:
        return tenant_context_for_slug(conn, DEFAULT_TENANT_SLUG).for_job("test_seed")


@pytest.fixture()
def tenant_connection(database_url: str, default_tenant) -> Iterator[psycopg.Connection]:  # noqa: ANN001
    """App-role connection with `app.tenant_id` = the default tenant for the whole session.

    Test-only shortcut for seeding and reading data with the database helpers. Production code
    never sets the tenant at session level: it uses short `tenant_tx` transactions.
    """
    from backend.db.database import get_connection

    conn = get_connection(database_url)
    conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(default_tenant.tenant_id),))
    conn.execute("SELECT set_config('app.all_projects_reason', 'job:test_seed', false)")
    try:
        yield conn
    finally:
        conn.close()


TEST_OIDC_ISSUER = "https://idp.test/realms/building"
TEST_OIDC_AUDIENCE = "building-intelligence-api"
TEST_OIDC_JWKS_URL = "https://idp.test/realms/building/protocol/openid-connect/certs"


class FakeOIDCProvider:
    """In-memory identity provider: an RSA key pair, its JWKS and a token factory."""

    def __init__(self) -> None:
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.kid = "test-key-1"
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.private_key.public_key()))
        public_jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        self.jwks: dict = {"keys": [public_jwk]}
        self.jwks_fetches = 0

    def token(self, *, private_key=None, kid: str | None = None, **overrides) -> str:  # noqa: ANN001
        """Return a signed access token; keyword overrides replace (None removes) claims."""
        import jwt

        now = int(time.time())
        claims: dict = {
            "iss": TEST_OIDC_ISSUER,
            "aud": TEST_OIDC_AUDIENCE,
            "sub": "user-123",
            "iat": now,
            "exp": now + 300,
            "email": "inspector@example.com",
            "name": "Ada Inspector",
        }
        for key, value in overrides.items():
            if value is None:
                claims.pop(key, None)
            else:
                claims[key] = value
        return jwt.encode(
            claims,
            private_key or self.private_key,
            algorithm="RS256",
            headers={"kid": kid or self.kid},
        )


@pytest.fixture()
def oidc_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeOIDCProvider]:
    """Enable auth against a local fake issuer whose JWKS is served without network."""
    import jwt

    from backend.core.auth import clear_token_validator_cache

    provider = FakeOIDCProvider()

    def _fetch_data(client: jwt.PyJWKClient) -> dict:
        assert client.uri == TEST_OIDC_JWKS_URL
        provider.jwks_fetches += 1
        return provider.jwks

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", _fetch_data)
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", TEST_OIDC_ISSUER)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", [TEST_OIDC_AUDIENCE])
    monkeypatch.setattr(settings, "OIDC_JWKS_URL", TEST_OIDC_JWKS_URL)
    monkeypatch.setattr(settings, "OIDC_CLIENT_ID", TEST_OIDC_AUDIENCE)
    clear_token_validator_cache()
    try:
        yield provider
    finally:
        clear_token_validator_cache()


# IdP role values mapped to tenant roles in both seeded tenants (tenant_role_mappings, ADR 0002).
# Tokens carry them in their `roles` claim, e.g. `oidc_provider.token(roles=[ADMIN_ROLE])`.
ADMIN_ROLE = "bi-admin"
AUDITOR_ROLE = "bi-auditor"
CREATOR_ROLE = "bi-creator"  # member allowed to create projects


@dataclass(frozen=True)
class SeededTenants:
    """Two tenants created with the owner role, mapped to the fake issuer's `tid` claims.

    Each maps the IdP roles ADMIN_ROLE, AUDITOR_ROLE and CREATOR_ROLE to tenant roles; a token
    without them makes a plain `member` (no project, cannot create projects).
    """

    a: object  # TenantContext of tenant-a, external id "org-a"
    b: object  # TenantContext of tenant-b, external id "org-b"


@pytest.fixture()
def two_tenants(empty_database: ThrowAwayDatabase, database_url: str) -> SeededTenants:
    """Create `tenant-a` (org-a) and `tenant-b` (org-b) for TEST_OIDC_ISSUER as the owner role."""
    from backend.db.database import get_connection
    from backend.db.memberships import upsert_role_mapping
    from backend.db.tenancy import add_tenant_identity, create_tenant, tenant_context_for_slug, tenant_tx

    with get_connection(empty_database.owner_url) as owner:
        for slug in ("tenant-a", "tenant-b"):
            create_tenant(owner, slug, slug.replace("-", " ").title())
            add_tenant_identity(owner, slug, TEST_OIDC_ISSUER, slug.replace("tenant-", "org-"))
            with tenant_tx(owner, tenant_context_for_slug(owner, slug)):
                upsert_role_mapping(owner, ADMIN_ROLE, "tenant_admin")
                upsert_role_mapping(owner, AUDITOR_ROLE, "auditor")
                upsert_role_mapping(owner, CREATOR_ROLE, "member", can_create_projects=True)
    with get_connection(database_url) as conn:  # seeding contexts: every project (see default_tenant)
        return SeededTenants(
            a=tenant_context_for_slug(conn, "tenant-a").for_job("test_seed"),
            b=tenant_context_for_slug(conn, "tenant-b").for_job("test_seed"),
        )


TEST_LOCAL_ISSUER = "https://bi.test"
TEST_LOCAL_AUDIENCE = "building-intelligence-api"


@dataclass
class LocalAuth:
    """Local accounts enabled with a throw-away Ed25519 signing key (see `local_auth`)."""

    private_key: object
    notifications: list  # backend.core.notifier.Notification objects sent


@pytest.fixture()
def local_auth(monkeypatch: pytest.MonkeyPatch) -> Iterator[LocalAuth]:
    """Enable local accounts: fresh signing key, cheap argon2 parameters, recorded notifications.

    Combine with `oidc_provider` to run both issuers side by side.
    """
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from backend.core import notifier
    from backend.core.local_tokens import LocalKeyRing, make_local_key, reset_keyring
    from backend.core.mfa import MfaKeyRing, key_id, reset_mfa_keyring

    key = ed25519.Ed25519PrivateKey.generate()
    signing = make_local_key(key)
    sent: list = []
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ISSUER", TEST_LOCAL_ISSUER)
    monkeypatch.setattr(settings, "LOCAL_AUTH_AUDIENCE", TEST_LOCAL_AUDIENCE)
    # Fast hashing in tests (production defaults: t=3, m=64 MiB, p=4).
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_TIME_COST", 1)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_MEMORY_KIB", 8192)
    monkeypatch.setattr(settings, "LOCAL_AUTH_ARGON2_PARALLELISM", 1)
    recorder = type("RecordingNotifier", (), {"send": lambda self, notification: sent.append(notification)})()
    notifier.set_notifier(recorder)
    reset_keyring(LocalKeyRing(signing=signing, keys={signing.kid: signing}))
    mfa_key = os.urandom(32)
    reset_mfa_keyring(MfaKeyRing(current=mfa_key, keys={key_id(mfa_key): mfa_key}))
    try:
        yield LocalAuth(private_key=key, notifications=sent)
    finally:
        reset_keyring()
        reset_mfa_keyring()
        notifier.set_notifier(None)
