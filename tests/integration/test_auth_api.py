"""API-level authentication tests (no database needed: requests stop at the auth layer)."""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend.core.config import settings
from backend.main import app
from tests.conftest import TEST_OIDC_ISSUER, FakeOIDCProvider


def _api_v1_endpoints() -> list[tuple[str, str]]:
    endpoints: list[tuple[str, str]] = []
    for route in app.routes:
        # /api/v1/auth/* (local accounts: login, refresh, ...) is reachable before authentication;
        # tests/integration/test_local_auth_api.py covers it.
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1") and not route.path.startswith("/api/v1/auth/"):
            path = re.sub(r"\{[^}]+\}", "1", route.path)
            endpoints.extend((method, path) for method in sorted(route.methods))
    return endpoints


@pytest.fixture()
def client() -> TestClient:
    # Not used as a context manager: the lifespan (DB init) is not needed here.
    return TestClient(app)


def test_every_api_v1_route_is_registered() -> None:
    paths = {path for _, path in _api_v1_endpoints()}
    assert "/api/v1/me" in paths
    assert "/api/v1/projects" in paths


@pytest.mark.parametrize(("method", "path"), _api_v1_endpoints())
def test_api_v1_routes_require_a_token_when_auth_enabled(
    client: TestClient, oidc_provider: FakeOIDCProvider, method: str, path: str
) -> None:
    response = client.request(method, path)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Bearer")


def test_invalid_token_is_rejected(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    token = oidc_provider.token(aud="another-api")

    response = client.get("/api/v1/projects", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert "invalid_token" in response.headers["WWW-Authenticate"]


def test_health_stays_open_when_auth_enabled(
    client: TestClient, oidc_provider: FakeOIDCProvider
) -> None:
    assert client.get("/health").status_code == 200


def test_me_returns_token_user(client: TestClient, oidc_provider: FakeOIDCProvider) -> None:
    token = oidc_provider.token(
        roles=["inspector"], groups=["team-a"], tid="tenant-1", preferred_username="ada"
    )

    response = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json() == {
        "sub": "user-123",
        "email": "inspector@example.com",
        "name": "Ada Inspector",
        "preferred_username": "ada",
        "roles": ["inspector"],
        "groups": ["team-a"],
        "tenant_id": "tenant-1",
        "tenant_ids": ["tenant-1"],
        "issuer": TEST_OIDC_ISSUER,
        "auth_method": "oidc",
        "available_tenants": [],  # no database in this test: /me answers from the token alone
    }


def test_me_returns_dev_user_when_auth_disabled(client: TestClient) -> None:
    response = client.get("/api/v1/me")

    assert response.status_code == 200
    assert response.json()["sub"] == settings.AUTH_DEV_USER_SUB
    assert response.json()["roles"] == settings.AUTH_DEV_ROLES
