"""API security baseline: headers, CORS, body limits, error handler, rate limits, uploads, startup guard."""

from __future__ import annotations

import asyncio
import logging
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import authorization
from backend.api.authorization import AuthContext, ProjectAccess, get_auth_context
from backend.api.dependencies import get_request_connection, get_tenant_context
from backend.api.modules import get_enabled_modules
from backend.api.middleware import API_CSP, SecurityMiddleware
from backend.core.config import settings
from backend.core.rate_limit import reset_limiters
from backend.core.rbac import TenantRole, tenant_permissions
from backend.modules.registry import all_keys as all_module_keys
from backend.core.startup_checks import InsecureConfigurationError
from backend.db.tenancy import TenantContext
from backend.main import app
from tests.conftest import FakeOIDCProvider

ALLOWED_ORIGIN = "http://localhost:5173"
PDF_BYTES = b"%PDF-1.4\n% test\n"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch):
    # No lifespan and no database: these tests stop before any query. The tenant and RBAC
    # dependencies (resolved before body validation) are replaced so the requests never connect.
    tenant = TenantContext(tenant_id=uuid.uuid4(), slug="no-db", user_id=uuid.uuid4())
    admin = AuthContext(
        tenant=tenant,
        user_id=tenant.user_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        permissions=tenant_permissions(TenantRole.TENANT_ADMIN),
    )
    monkeypatch.setattr(
        authorization,
        "load_project_access",
        lambda _conn, auth, project_id: ProjectAccess(auth, project_id, None, auth.project_permissions(None)),
    )
    app.dependency_overrides[get_request_connection] = lambda: None
    app.dependency_overrides[get_tenant_context] = lambda: tenant
    app.dependency_overrides[get_auth_context] = lambda: admin
    app.dependency_overrides[get_enabled_modules] = all_module_keys
    try:
        yield TestClient(app)
    finally:
        for dependency in (get_request_connection, get_tenant_context, get_auth_context, get_enabled_modules):
            app.dependency_overrides.pop(dependency, None)


@pytest.fixture()
def rate_limited(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "RATE_LIMIT_UPLOAD_PER_MINUTE", 2)
    reset_limiters()
    yield
    reset_limiters()


# --- Security headers --------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/health", "/api/v1/me", "/api/v1/does-not-exist"])
def test_security_headers_on_every_response(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Content-Security-Policy"] == API_CSP
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert "Strict-Transport-Security" not in response.headers
    assert len(response.headers["X-Request-ID"]) >= 8


def test_api_responses_are_not_cached(client: TestClient) -> None:
    assert client.get("/api/v1/me").headers["Cache-Control"] == "no-store"


def test_hsts_when_enabled(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "HSTS_ENABLED", True)
    monkeypatch.setattr(settings, "HSTS_MAX_AGE_SECONDS", 600)

    response = client.get("/health")

    assert response.headers["Strict-Transport-Security"] == "max-age=600; includeSubDomains"


def test_docs_get_a_csp_that_lets_swagger_load(client: TestClient) -> None:
    response = client.get("/docs")

    assert response.status_code == 200
    csp = response.headers["Content-Security-Policy"]
    assert "https://cdn.jsdelivr.net" in csp
    assert "frame-ancestors 'none'" in csp


def test_request_id_is_propagated_or_replaced(client: TestClient) -> None:
    kept = client.get("/health", headers={"X-Request-ID": "client-req-0001"})
    replaced = client.get("/health", headers={"X-Request-ID": "bad id\nInjected: 1"})

    assert kept.headers["X-Request-ID"] == "client-req-0001"
    assert replaced.headers["X-Request-ID"] != "bad id\nInjected: 1"
    assert "Injected" not in replaced.headers


# --- CORS ----------------------------------------------------------------------------------


def _preflight(client: TestClient, origin: str, method: str = "POST", headers: str = "authorization,content-type"):
    return client.options(
        "/api/v1/projects",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_cors_preflight_from_allowed_origin(client: TestClient) -> None:
    response = _preflight(client, ALLOWED_ORIGIN)

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN
    assert "Access-Control-Allow-Credentials" not in response.headers
    allowed_methods = response.headers["Access-Control-Allow-Methods"]
    assert "POST" in allowed_methods
    assert "PUT" not in allowed_methods
    assert "*" not in allowed_methods


def test_cors_rejects_unknown_origin_method_and_header(client: TestClient) -> None:
    unknown_origin = _preflight(client, "https://evil.example")
    bad_method = _preflight(client, ALLOWED_ORIGIN, method="PUT")
    bad_header = _preflight(client, ALLOWED_ORIGIN, headers="x-evil")

    assert unknown_origin.status_code == 400
    assert "Access-Control-Allow-Origin" not in unknown_origin.headers
    assert bad_method.status_code == 400
    assert bad_header.status_code == 400


def test_cors_simple_request_exposes_safe_headers(client: TestClient) -> None:
    response = client.get("/api/v1/me", headers={"Origin": ALLOWED_ORIGIN})
    evil = client.get("/api/v1/me", headers={"Origin": "https://evil.example"})

    assert response.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN
    assert "content-disposition" in response.headers["Access-Control-Expose-Headers"].lower()
    assert "Access-Control-Allow-Origin" not in evil.headers


# --- Body size limits ----------------------------------------------------------------------


def test_json_body_over_limit_is_rejected_before_the_route(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "MAX_REQUEST_BODY_BYTES", 100)

    response = client.post("/api/v1/projects", json={"name": "x" * 500})

    assert response.status_code == 413
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_upload_route_uses_the_upload_limit(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "MAX_REQUEST_BODY_BYTES", 100)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)

    small = client.post(
        "/api/v1/projects/abc/files",  # invalid id: 422 proves the body got past the middleware
        files={"uploaded_file": ("a.pdf", PDF_BYTES * 20, "application/pdf")},
    )
    huge = client.post(
        "/api/v1/projects/abc/files",
        files={"uploaded_file": ("a.pdf", b"0" * (2 * 1024 * 1024), "application/pdf")},
    )

    assert small.status_code == 422
    assert huge.status_code == 413


def test_streamed_body_without_content_length_is_cut_off(monkeypatch) -> None:
    """Chunked bodies are counted as they arrive, not trusted from Content-Length."""
    monkeypatch.setattr(settings, "MAX_REQUEST_BODY_BYTES", 10)
    mini = FastAPI()

    @mini.post("/echo")
    async def echo(payload: dict) -> dict:
        return payload

    wrapped = SecurityMiddleware(mini, settings=settings)
    chunks = [b'{"a": "', b"x" * 20, b'"}']
    sent: list[dict] = []

    async def receive() -> dict:
        body = chunks.pop(0) if chunks else b""
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/echo",
        "raw_path": b"/echo",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "scheme": "http",
        "root_path": "",
    }
    asyncio.run(wrapped(scope, receive, send))

    assert sent[0]["status"] == 413


# --- Error handling ------------------------------------------------------------------------


def test_unhandled_errors_return_generic_500_with_request_id(caplog: pytest.LogCaptureFixture) -> None:
    mini = FastAPI()
    mini.add_middleware(SecurityMiddleware, settings=settings)

    @mini.get("/boom")
    def boom() -> None:
        raise RuntimeError('relation "secret_table" does not exist: SELECT * FROM secret_table')

    with caplog.at_level(logging.ERROR):
        response = TestClient(mini).get("/boom", headers={"X-Request-ID": "trace-me-1234"})

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error.", "request_id": "trace-me-1234"}
    assert "secret_table" not in response.text
    assert "Traceback" not in response.text
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    # The full error stays in the server log, correlated with the request id.
    assert "secret_table" in caplog.text
    assert any(record.levelno == logging.ERROR and record.exc_info for record in caplog.records)


# --- Rate limiting -------------------------------------------------------------------------


def test_chat_is_rate_limited_per_client(client: TestClient, rate_limited) -> None:
    # An invalid body (422) still consumes a token: the limit runs before body validation.
    statuses = [client.post("/api/v1/projects/1/chat", json={}).status_code for _ in range(3)]

    assert statuses == [422, 422, 429]
    blocked = client.post("/api/v1/projects/1/chat", json={})
    assert int(blocked.headers["Retry-After"]) >= 1


def test_rate_limit_is_per_user_and_after_authentication(
    client: TestClient, rate_limited, oidc_provider: FakeOIDCProvider
) -> None:
    alice = {"Authorization": f"Bearer {oidc_provider.token(sub='alice')}"}
    bob = {"Authorization": f"Bearer {oidc_provider.token(sub='bob')}"}

    alice_statuses = [client.post("/api/v1/projects/1/chat", json={}, headers=alice).status_code for _ in range(3)]
    bob_status = client.post("/api/v1/projects/1/chat", json={}, headers=bob).status_code
    anonymous_status = client.post("/api/v1/projects/1/chat", json={}).status_code

    assert alice_statuses == [422, 422, 429]
    assert bob_status == 422
    assert anonymous_status == 401


def test_rate_limit_disabled_in_tests_by_default(client: TestClient) -> None:
    statuses = {client.post("/api/v1/projects/1/chat", json={}).status_code for _ in range(30)}
    assert statuses == {422}


def test_chat_question_length_is_bounded(client: TestClient) -> None:
    too_long = "x" * (settings.CHAT_QUESTION_MAX_CHARS + 1)

    assert client.post("/api/v1/projects/1/chat", json={"question": ""}).status_code == 422
    assert client.post("/api/v1/projects/1/chat", json={"question": too_long}).status_code == 422


# --- Uploads (database needed for the project lookup) -------------------------------------


@pytest.fixture()
def upload_client(monkeypatch: pytest.MonkeyPatch, database_url: str, default_tenant):  # noqa: ANN001
    async def _no_ingestion(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr("backend.api.routes.files._run_ingestion_task", _no_ingestion)
    with TestClient(app) as test_client:
        project_id = int(test_client.post("/api/v1/projects", json={"name": "Upload security"}).json()["id"])
        files_dir = (
            settings.STORAGE_ROOT / "tenants" / str(default_tenant.tenant_id) / "projects" / str(project_id) / "files"
        )
        yield test_client, project_id, files_dir


def _upload(test_client: TestClient, project_id: int, filename: str, content: bytes):
    return test_client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"uploaded_file": (filename, content, "application/octet-stream")},
    )


def test_upload_sanitizes_traversal_and_stays_in_project_dir(upload_client) -> None:
    test_client, project_id, files_dir = upload_client

    response = _upload(test_client, project_id, "../../../../etc/cron.d/evil.pdf", PDF_BYTES)

    assert response.status_code == 201
    assert response.json()["filename"] == "evil.pdf"
    stored = list(files_dir.iterdir())
    assert [path.name for path in stored] == [f"{response.json()['id']}_evil.pdf"]
    assert not (settings.STORAGE_ROOT / "etc").exists()


def test_upload_duplicate_names_do_not_overwrite(upload_client) -> None:
    test_client, project_id, files_dir = upload_client

    first = _upload(test_client, project_id, "report.pdf", PDF_BYTES)
    second = _upload(test_client, project_id, "report.pdf", PDF_BYTES + b"v2")

    assert (first.json()["filename"], second.json()["filename"]) == ("report.pdf", "report.pdf")
    assert first.json()["id"] != second.json()["id"]
    assert (files_dir / f"{first.json()['id']}_report.pdf").read_bytes() == PDF_BYTES
    assert (files_dir / f"{second.json()['id']}_report.pdf").read_bytes() == PDF_BYTES + b"v2"


@pytest.mark.parametrize(
    ("filename", "content", "status"),
    [
        ("payload.exe", b"MZ\x90\x00", 415),
        ("spoofed.pdf", b"<html><script>alert(1)</script></html>", 415),
        ("spoofed.ifc", PDF_BYTES, 415),
        ("empty.pdf", b"", 400),
        ("..", PDF_BYTES, 400),
    ],
)
def test_upload_rejects_bad_files(upload_client, filename: str, content: bytes, status: int) -> None:
    test_client, project_id, files_dir = upload_client

    response = _upload(test_client, project_id, filename, content)

    assert response.status_code == status
    assert test_client.get(f"/api/v1/projects/{project_id}/files").json() == []
    assert not files_dir.exists() or list(files_dir.iterdir()) == []


def test_upload_is_rate_limited(upload_client, rate_limited) -> None:
    test_client, project_id, _ = upload_client

    statuses = [_upload(test_client, project_id, f"r{i}.pdf", PDF_BYTES).status_code for i in range(3)]

    assert statuses == [201, 201, 429]


# --- Startup guard -------------------------------------------------------------------------


def test_app_refuses_to_start_in_production_with_auth_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)

    with pytest.raises(InsecureConfigurationError, match="AUTH_ENABLED"):
        with TestClient(app):
            pass
