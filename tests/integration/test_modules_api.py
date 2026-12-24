"""Per-tenant module enablement (ADR 0003, plan steps 15-16).

Defaults, the modules API (audited toggles), 404 on routes of disabled modules, isolation
between tenants, agent tool filtering, hooks skipped for disabled modules, and the CLI.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.core.types import SourceType
from backend.db.database import create_file, create_project, get_connection
from backend.db.emission_factors import create_dataset, insert_factors
from backend.db.modules import enabled_module_keys, set_module_enabled
from backend.db.tenancy import tenant_tx
from backend.main import app
from backend.pipeline.connectors.base import (
    Chunk,
    ConnectorStatus,
    ExtractionResult,
    ValidationReport,
)
from backend.pipeline.orchestrator import ingest_file, ingest_project_address
from backend.rag import chain as chain_module
from backend.tenants import main as tenants_cli
from tests.conftest import ADMIN_ROLE, FakeOIDCProvider, SeededTenants

ALL = ["cadastre", "carbon", "core"]


def _toggle(database_url: str, tenant, key: str, enabled: bool) -> None:  # noqa: ANN001
    with get_connection(database_url) as conn, tenant_tx(conn, tenant):
        set_module_enabled(conn, key, enabled)


# --------------------------------------------------------------------------- defaults


def test_existing_tenant_rows_are_seeded_by_the_migration(
    database_url: str, default_tenant
) -> None:  # noqa: ANN001
    with get_connection(database_url) as conn, tenant_tx(conn, default_tenant):
        rows = conn.execute(
            "SELECT module_key, enabled FROM tenant_modules ORDER BY module_key"
        ).fetchall()
        assert [(r["module_key"], r["enabled"]) for r in rows] == [
            ("cadastre", True),
            ("carbon", True),
        ]
        assert enabled_module_keys(conn) == set(ALL)


def test_new_tenants_get_the_default_modules(
    database_url: str, two_tenants: SeededTenants
) -> None:
    with get_connection(database_url) as conn, tenant_tx(conn, two_tenants.a):
        assert (
            conn.execute("SELECT count(*) AS n FROM tenant_modules").fetchone()["n"]
            == 0
        )
        assert enabled_module_keys(conn) == set(ALL)


# --------------------------------------------------------------------------- API (dev mode)


@pytest.fixture()
def client(database_url: str, default_tenant, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN001
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "backend.modules.cadastre.hooks.ingest_project_address",
        lambda **kw: calls.append(kw) or {"status": "success", "chunk_count": 0},
    )
    monkeypatch.setattr(
        "backend.api.routes.chat.run_chat_graph",
        lambda **kw: (
            calls.append(kw)
            or {"route": "vector_search", "response": "ok", "sources": []}
        ),
    )
    with TestClient(app) as test_client:
        test_client.calls = calls
        yield test_client


def test_modules_listing_and_me_access(client: TestClient) -> None:
    modules = {m["key"]: m for m in client.get("/api/v1/modules").json()}
    assert sorted(modules) == sorted([*ALL, "corpora"])
    assert (
        modules["core"]["core"]
        and modules["carbon"]["enabled"]
        and modules["cadastre"]["enabled"]
    )
    assert modules["corpora"]["enabled"] is False  # opt-in (licensed content)
    assert modules["carbon"]["tools"] == ["carbon_summary"]
    assert client.get("/api/v1/me/access").json()["modules"] == ALL


def test_disabled_module_routes_answer_404_and_data_is_kept(
    client: TestClient, database_url: str, default_tenant
) -> None:  # noqa: ANN001
    project = client.post("/api/v1/projects", json={"name": "P"}).json()["id"]
    carbon, cadastre = (
        f"/api/v1/projects/{project}/carbon",
        f"/api/v1/projects/{project}/cadastre",
    )
    assert client.get(carbon).status_code == 200

    response = client.put("/api/v1/admin/modules/carbon", json={"enabled": False})
    assert response.status_code == 200 and response.json()["enabled"] is False
    assert client.get(carbon).status_code == 404
    assert client.get(cadastre).status_code == 200
    assert (
        client.get(f"/api/v1/projects/{project}").status_code == 200
    )  # core is untouched
    assert client.get("/api/v1/me/access").json()["modules"] == ["cadastre", "core"]
    # Also for a project that does not exist: the module looks absent, whatever the project.
    assert client.get("/api/v1/projects/999999/carbon").status_code == 404

    assert (
        client.put("/api/v1/admin/modules/carbon", json={"enabled": True}).json()[
            "enabled"
        ]
        is True
    )
    assert client.get(carbon).status_code == 200

    with get_connection(database_url) as conn, tenant_tx(conn, default_tenant):
        events = conn.execute(
            "SELECT action, resource, details FROM audit_events WHERE action = 'tenant.manage_modules' ORDER BY id"
        ).fetchall()
    assert [(e["resource"], e["details"]["enabled"]) for e in events] == [
        ("module:carbon", False),
        ("module:carbon", True),
    ]


def test_toggle_errors(client: TestClient) -> None:
    assert (
        client.put("/api/v1/admin/modules/core", json={"enabled": False}).status_code
        == 409
    )
    assert (
        client.put("/api/v1/admin/modules/core", json={"enabled": True}).status_code
        == 200
    )
    assert (
        client.put("/api/v1/admin/modules/nope", json={"enabled": True}).status_code
        == 404
    )
    assert client.put("/api/v1/admin/modules/carbon", json={}).status_code == 422


def test_cadastre_hook_skipped_when_disabled(client: TestClient) -> None:
    client.post("/api/v1/projects", json={"name": "With address", "address": "1 Rue A"})
    assert [c["address"] for c in client.calls] == ["1 Rue A"]
    client.put("/api/v1/admin/modules/cadastre", json={"enabled": False})
    client.calls.clear()
    assert (
        client.post(
            "/api/v1/projects", json={"name": "Again", "address": "2 Rue B"}
        ).status_code
        == 201
    )
    assert client.calls == []


def test_chat_passes_the_enabled_modules(client: TestClient) -> None:
    project = client.post("/api/v1/projects", json={"name": "Chat"}).json()["id"]
    client.put("/api/v1/admin/modules/carbon", json={"enabled": False})
    client.calls.clear()
    assert (
        client.post(
            f"/api/v1/projects/{project}/chat", json={"question": "Carbon?"}
        ).status_code
        == 200
    )
    (call,) = client.calls
    assert call["modules"] == {"core", "cadastre"}


# --------------------------------------------------------------------------- tenant isolation, RBAC


def test_enablement_is_per_tenant_and_admin_only(
    database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider
) -> None:
    admin_a = {
        "Authorization": f"Bearer {oidc_provider.token(sub='admin-a', tid='org-a', roles=[ADMIN_ROLE])}"
    }
    admin_b = {
        "Authorization": f"Bearer {oidc_provider.token(sub='admin-b', tid='org-b', roles=[ADMIN_ROLE])}"
    }
    member_a = {
        "Authorization": f"Bearer {oidc_provider.token(sub='member-a', tid='org-a')}"
    }
    with TestClient(app) as client:
        assert (
            client.put(
                "/api/v1/admin/modules/cadastre",
                json={"enabled": False},
                headers=member_a,
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/api/v1/admin/modules/cadastre",
                json={"enabled": False},
                headers=admin_a,
            ).status_code
            == 200
        )
        project_b = client.post(
            "/api/v1/projects", json={"name": "B"}, headers=admin_b
        ).json()["id"]
        project_a = client.post(
            "/api/v1/projects", json={"name": "A"}, headers=admin_a
        ).json()["id"]
        assert (
            client.get(
                f"/api/v1/projects/{project_a}/cadastre", headers=admin_a
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/projects/{project_b}/cadastre", headers=admin_b
            ).status_code
            == 200
        )
        assert client.get("/api/v1/me/access", headers=member_a).json()["modules"] == [
            "carbon",
            "core",
        ]
        assert client.get("/api/v1/me/access", headers=admin_b).json()["modules"] == ALL


# --------------------------------------------------------------------------- agent tools


def test_agent_tools_follow_the_tenant_modules(
    database_url: str, default_tenant
) -> None:  # noqa: ANN001
    with get_connection(database_url) as conn:
        with tenant_tx(conn, default_tenant):
            project = create_project(conn, name="Tools")

        def names(**kwargs: Any) -> list[str]:
            return [
                t.name
                for t in chain_module._build_tools(
                    conn, default_tenant, project, **kwargs
                )
            ]

        assert names() == ["vector_search", "sql_query", "carbon_summary"]
        _toggle(database_url, default_tenant, "carbon", False)
        assert names() == ["vector_search", "sql_query"]  # read from tenant_modules
        assert names(modules={"core", "carbon"}) == [
            "vector_search",
            "sql_query",
            "carbon_summary",
        ]
        assert names(
            modules={"core", "carbon"}, permissions=frozenset({"chat.ask"})
        ) == ["vector_search", "sql_query"]
        assert names(permissions=frozenset()) == []


# --------------------------------------------------------------------------- ingestion hooks


def _fake_ifc_connector(*_args: Any, **_kwargs: Any):  # noqa: ANN202
    class _Connector:
        def run(self) -> ExtractionResult:
            chunk = Chunk(
                text="IfcWall concrete",
                source_type=SourceType.IFC,
                source_id="wall-1",
                metadata={
                    "guid": "wall-1",
                    "ifc_type": "IfcWall",
                    "volume_m3": 3.0,
                    "materials": ["Concrete"],
                },
            )
            return ExtractionResult(
                status=ConnectorStatus.SUCCESS,
                chunks=[chunk],
                validation=ValidationReport(is_valid=True),
            )

    return _Connector()


@pytest.mark.parametrize("carbon_enabled", [True, False])
def test_ifc_ingestion_writes_carbon_only_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
    default_tenant,
    carbon_enabled: bool,  # noqa: ANN001
) -> None:
    dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)

    def _embed(chunks: list[Chunk]) -> list[Chunk]:
        for chunk in chunks:
            chunk.embedding = [0.01] * dim
        return chunks

    monkeypatch.setattr("backend.pipeline.orchestrator.embed_chunks", _embed)
    monkeypatch.setattr(
        "backend.pipeline.orchestrator._get_connector", _fake_ifc_connector
    )
    _toggle(database_url, default_tenant, "carbon", carbon_enabled)
    ifc_path = tmp_path / "model.ifc"
    ifc_path.write_text("ISO-10303-21;\nHEADER;\nENDSEC;\n")
    with get_connection(database_url) as conn:
        with tenant_tx(conn, default_tenant):
            # Fake test factor (14 kgCO2e/m3), not a real value.
            dataset = create_dataset(
                conn, {"name": "Test factors", "dataset_version": "1", "licence_name": "test", "commercial_use_allowed": True}
            )
            insert_factors(conn, dataset, [{
                "material_key": "concrete", "declared_unit": "m3", "kgco2e_per_unit": 14.0,
                "lifecycle_modules": "A1-A3", "data_quality_tier": "generic", "aliases": [],
            }])
            project = create_project(conn, name="IFC")
            file_id = create_file(
                conn, project, "model.ifc", "ifc", file_path=str(ifc_path)
            )
        result = asyncio.run(
            ingest_file(project, file_id, ifc_path, conn, default_tenant)
        )
        with tenant_tx(conn, default_tenant):
            carbon_rows = conn.execute(
                "SELECT material, carbon_kgco2e FROM carbon_reports"
            ).fetchall()
    assert result["status"] == "success" and result["chunk_count"] == 1
    assert [(r["material"], r["carbon_kgco2e"]) for r in carbon_rows] == (
        [("Concrete", 42.0)] if carbon_enabled else []
    )


def test_address_ingestion_fails_when_cadastre_is_disabled(
    database_url: str, default_tenant
) -> None:  # noqa: ANN001
    _toggle(database_url, default_tenant, "cadastre", False)
    with get_connection(database_url) as conn:
        with tenant_tx(conn, default_tenant):
            project = create_project(conn, name="No cadastre")
        result = ingest_project_address(project, "1 Rue A", conn, default_tenant)
    assert result["status"] == "failed"
    assert result["error_msg"] == "Unsupported source type: api"


# --------------------------------------------------------------------------- CLI


def test_cli_lists_and_toggles_modules(
    database_url: str, default_tenant, capsys: pytest.CaptureFixture
) -> None:  # noqa: ANN001
    assert (
        tenants_cli(
            ["--database-url", database_url, "disable-module", "default", "cadastre"]
        )
        == 0
    )
    assert tenants_cli(["--database-url", database_url, "modules", "default"]) == 0
    out = capsys.readouterr().out
    assert "Module 'cadastre' is disabled" in out
    lines = {
        line.split()[0]: line.split()[1:3]
        for line in out.splitlines()
        if line and not line.startswith("Module")
    }
    assert lines == {
        "core": ["enabled", "core"],
        "carbon": ["enabled", "tenant"],
        "cadastre": ["disabled", "tenant"],
        "corpora": ["disabled", "default"],
    }
    assert (
        tenants_cli(
            ["--database-url", database_url, "disable-module", "default", "core"]
        )
        == 1
    )
    assert "core module" in capsys.readouterr().err
    with get_connection(database_url) as conn, tenant_tx(conn, default_tenant):
        event = conn.execute(
            "SELECT resource, details FROM audit_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert event["resource"] == "module:cadastre" and event["details"]["via"] == "cli"
