"""Shared pytest fixtures.

Database tests run against a real PostgreSQL + pgvector server. Each test gets its own
throw-away database, created on the server pointed to by `TEST_DATABASE_URL`
(defaults to `DATABASE_URL`). Tests needing a database are skipped when no server is reachable.

Start one locally with:  docker compose up -d db
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from backend.core.config import settings

# A small model keeps the test suite fast; production defaults to BAAI/bge-m3.
TEST_EMBEDDING_MODEL = os.getenv("TEST_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")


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
    }
    settings.EMBEDDING_MODEL = TEST_EMBEDDING_MODEL
    settings.LLM_PROVIDER = "mistral"
    settings.LLM_MODEL = "mistral-large-latest"
    settings.MISTRAL_API_KEY = settings.MISTRAL_API_KEY or "test-key"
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
    base = os.getenv("TEST_DATABASE_URL") or settings.DATABASE_URL
    return make_conninfo(base, dbname="postgres")


@pytest.fixture()
def database_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Create an isolated database for one test and point settings.DATABASE_URL to it."""
    admin_conninfo = _admin_conninfo()
    db_name = f"bi_test_{uuid.uuid4().hex[:12]}"
    try:
        admin = psycopg.connect(admin_conninfo, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable for tests ({exc.__class__.__name__}).")

    with admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

    params = conninfo_to_dict(admin_conninfo)
    params["dbname"] = db_name
    url = make_conninfo(**params)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    try:
        yield url
    finally:
        with psycopg.connect(admin_conninfo, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


@pytest.fixture()
def connection(database_url: str) -> Iterator[psycopg.Connection]:
    """Provide a connection to an isolated, initialized database."""
    from backend.db.database import get_connection, init_db

    conn = get_connection(database_url)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()
