"""Emission-factor library (carbon module, migration core/0018).

- API: dataset CRUD, CSV import (validated, all or nothing, replace), factor pages, RBAC
  (`carbon.manage_factors`), module gating, audit.
- Calculation: only active, valid, commercially licensed datasets are used; the carbon summary
  records the factor, dataset, licence, tier and unit conversion; unmatched materials are listed;
  recalculation works from the stored quantities; deleting a dataset resets its results.
- CLI: `python -m backend.emission_factors`.
- Migration: results computed with the former built-in factors are cleared.

Every factor value in this file is fake test data, not a real emission factor.
"""

from __future__ import annotations

import json
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.db import migrate
from backend.db.database import create_carbon_report, create_chunk, create_project, get_connection
from backend.db.migrate import MigrationSource, upgrade
from backend.db.tenancy import TenantContext, tenant_tx
from backend.emission_factors import main as factors_cli
from backend.main import app
from backend.rag import chain as chain_module
from tests.conftest import ADMIN_ROLE, FakeOIDCProvider, SeededTenants, ThrowAwayDatabase

CSV = (
    "material_key,declared_unit,kgco2e_per_unit,data_quality_tier,aliases,density_kg_m3,module_d_kgco2e_per_unit\n"
    "test concrete,m3,100,generic,beton,,\n"
    "test steel,kg,2,epd_specific,,1000,-0.5\n"
)


def _headers(provider: FakeOIDCProvider, sub: str, tid: str, roles: list[str] | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {provider.token(sub=sub, tid=tid, roles=roles or [])}"}


def _ok(response) -> Any:  # noqa: ANN001
    assert response.status_code < 400, (response.request.method, str(response.request.url), response.text)
    return response.json() if response.content else None


class World:
    def __init__(self, client: TestClient, provider: FakeOIDCProvider, tenants: SeededTenants, database_url: str):
        self.client, self.provider, self.tenants, self.database_url = client, provider, tenants, database_url
        self.alice = _headers(provider, "alice", "org-a", [ADMIN_ROLE])
        self.project = _ok(client.post("/api/v1/projects", json={"name": "A"}, headers=self.alice))["id"]

    def dataset(self, name: str = "Test factors", **extra: Any) -> dict[str, Any]:
        body = {"name": name, "dataset_version": "0.1", "licence_name": "Test licence", "commercial_use_allowed": True, **extra}
        return _ok(self.client.post("/api/v1/emission-factors/datasets", json=body, headers=self.alice))

    def upload(self, dataset_id: int, content: str, **params: Any):  # noqa: ANN201
        return self.client.post(
            f"/api/v1/emission-factors/datasets/{dataset_id}/import",
            files={"uploaded_file": ("factors.csv", content.encode(), "text/csv")},
            params=params,
            headers=self.alice,
        )

    def elements(self, *rows: tuple[str, dict[str, float]]) -> None:
        """IFC element quantities as the carbon hook stores them (status pending)."""
        with get_connection(self.database_url) as conn, tenant_tx(conn, self.tenants.a):
            for material, quantities in rows:
                create_carbon_report(conn, self.project, None, material, ifc_type="IfcWall", **quantities)

    def carbon(self, recalculate: bool = False) -> dict[str, Any]:
        base = f"/api/v1/projects/{self.project}/carbon"
        if recalculate:
            return _ok(self.client.post(f"{base}/recalculate", headers=self.alice))
        return _ok(self.client.get(base, headers=self.alice))


@pytest.fixture()
def world(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider, monkeypatch) -> World:  # noqa: ANN001
    monkeypatch.setattr("backend.modules.cadastre.hooks.ingest_project_address", lambda **_kw: {"status": "skipped"})
    with TestClient(app) as client:
        yield World(client, oidc_provider, two_tenants, database_url)


def test_dataset_crud_import_and_audit(world: World) -> None:
    client, alice = world.client, world.alice
    dataset = world.dataset(publisher="Test publisher", source_uri="https://example.org/dataset")
    assert dataset["usable"] and dataset["factor_count"] == 0
    assert client.post(
        "/api/v1/emission-factors/datasets",
        json={"name": "TEST FACTORS", "dataset_version": "0.1", "licence_name": "x", "commercial_use_allowed": True},
        headers=alice,
    ).status_code == 409
    missing_statement = {"name": "No licence statement", "dataset_version": "1", "licence_name": "x"}
    assert client.post("/api/v1/emission-factors/datasets", json=missing_statement, headers=alice).status_code == 422
    bad_dates = {**missing_statement, "commercial_use_allowed": True, "valid_from": "2027-01-01", "valid_until": "2026-01-01"}
    assert client.post("/api/v1/emission-factors/datasets", json=bad_dates, headers=alice).status_code == 422

    imported = _ok(world.upload(dataset["id"], CSV))
    assert (imported["imported"], imported["factor_count"]) == (2, 2)
    # Same keys again: refused, nothing added; replace swaps the factors.
    assert world.upload(dataset["id"], CSV).status_code == 409
    # One bad row: the whole file is refused.
    bad = world.upload(dataset["id"], CSV + "test glass,litre,1,generic,,,\n", replace="true")
    assert bad.status_code == 422 and "Line 4: declared_unit" in bad.json()["detail"]
    assert _ok(client.get(f"/api/v1/emission-factors/datasets/{dataset['id']}", headers=alice))["factor_count"] == 2
    assert _ok(world.upload(dataset["id"], CSV, replace="true"))["factor_count"] == 2
    not_csv = client.post(
        f"/api/v1/emission-factors/datasets/{dataset['id']}/import",
        files={"uploaded_file": ("factors.pdf", b"%PDF-1.4", "application/pdf")},
        headers=alice,
    )
    assert not_csv.status_code == 415

    page = client.get(f"/api/v1/emission-factors/datasets/{dataset['id']}/factors", params={"limit": 1}, headers=alice)
    assert [f["material_key"] for f in page.json()] == ["test concrete"] and page.headers["X-Next-Cursor"]
    second = _ok(client.get(
        f"/api/v1/emission-factors/datasets/{dataset['id']}/factors",
        params={"limit": 1, "cursor": page.headers["X-Next-Cursor"]},
        headers=alice,
    ))
    assert second[0]["material_key"] == "test steel" and second[0]["module_d_kgco2e_per_unit"] == -0.5

    updated = _ok(client.patch(
        f"/api/v1/emission-factors/datasets/{dataset['id']}", json={"status": "retired"}, headers=alice
    ))
    assert updated["status"] == "retired" and not updated["usable"]
    assert client.patch(
        f"/api/v1/emission-factors/datasets/{dataset['id']}", json={"licence_name": None}, headers=alice
    ).status_code == 422
    assert client.delete(f"/api/v1/emission-factors/datasets/{dataset['id']}", headers=alice).status_code == 204
    assert client.get(f"/api/v1/emission-factors/datasets/{dataset['id']}", headers=alice).status_code == 404

    events = _ok(client.get("/api/v1/admin/audit-events", headers=alice))
    ops = [e["details"].get("op") for e in events if e["action"] == "carbon.manage_factors" and e["outcome"] == "allowed"]
    assert sorted(ops) == ["create", "delete", "import", "import", "update"]


def test_only_members_with_the_permission_and_the_module(world: World) -> None:
    member = _headers(world.provider, "member", "org-a")
    assert world.client.get("/api/v1/emission-factors/datasets", headers=member).status_code == 403
    _ok(world.client.put("/api/v1/admin/modules/carbon", json={"enabled": False}, headers=world.alice))
    assert world.client.get("/api/v1/emission-factors/datasets", headers=world.alice).status_code == 404


def test_carbon_is_computed_from_usable_factors_with_provenance(world: World) -> None:
    world.elements(
        ("Test concrete", {"volume_m3": 2.0}),
        ("Beton", {"volume_m3": 1.0}),  # alias
        ("Test steel beam", {"volume_m3": 0.5}),  # partial match, kg via the factor's density
        ("Test glass", {"volume_m3": 1.0}),  # no factor
    )
    empty = world.carbon()
    assert empty["matched_count"] == 0 and empty["unmatched_count"] == 4
    assert empty["datasets_used"] == [] and "No emission factor was applied" in empty["disclaimer"]

    # Not usable: no commercial use, draft, expired. They are ignored.
    yesterday = (date.today() - timedelta(days=2)).isoformat()
    for extra in (
        {"name": "Non commercial", "commercial_use_allowed": False},
        {"name": "Draft", "status": "draft"},
        {"name": "Expired", "valid_until": yesterday},
    ):
        _ok(world.upload(world.dataset(**extra)["id"], CSV.replace(",100,", ",999,")))
    assert world.carbon(recalculate=True)["matched_count"] == 0

    dataset = world.dataset()
    _ok(world.upload(dataset["id"], CSV))
    summary = world.carbon(recalculate=True)
    assert (summary["matched_count"], summary["unmatched_count"]) == (3, 1)
    assert summary["total_kgco2e"] == pytest.approx(2 * 100 + 1 * 100 + 0.5 * 1000 * 2)
    assert summary["total_module_d_kgco2e"] == pytest.approx(0.5 * 1000 * -0.5)  # reported apart
    assert summary["unmatched_materials"] == ["Test glass"]
    assert summary["datasets_used"] == [
        {"dataset_name": "Test factors", "dataset_version": "0.1", "licence_name": "Test licence", "rows": 3}
    ]
    assert "Test factors 0.1 (licence: Test licence)" in summary["disclaimer"]
    rows = {row["material"]: row for row in summary["rows"]}
    steel = rows["Test steel beam"]
    assert (steel["status"], steel["declared_unit"], steel["data_quality_tier"]) == ("matched", "kg", "epd_specific")
    assert steel["factor_source"] == "Test factors 0.1" and steel["licence_name"] == "Test licence"
    assert "density 1000 kg/m3 (factor)" in steel["unit_conversion"] and steel["factor_id"]
    glass = rows["Test glass"]
    assert glass["status"] == "no_factor" and glass["carbon_kgco2e"] is None and glass["calculation_note"]

    # The assistant tool reports the same figures and the unmatched material.
    with get_connection(world.database_url) as conn:
        tenant = world.tenants.a
        tools = {tool.name: tool for tool in chain_module._build_tools(conn, tenant, world.project)}
        payload = json.loads(tools["carbon_summary"].invoke({"query": "carbon"}))
    assert {row["material"] for row in payload["summary"]} == {"Test concrete", "Beton", "Test steel beam"}
    assert payload["unmatched_materials"] == [{"material": "Test glass", "elements": 1}]

    # Deleting the dataset resets the rows computed with it.
    assert world.client.delete(f"/api/v1/emission-factors/datasets/{dataset['id']}", headers=world.alice).status_code == 204
    after = world.carbon()
    assert after["matched_count"] == 0 and {r["status"] for r in after["rows"]} == {"pending", "no_factor"}


def test_tenant_wide_recalculation_and_permissions(world: World) -> None:
    world.elements(("Test concrete", {"volume_m3": 1.0}))
    _ok(world.upload(world.dataset()["id"], CSV))
    totals = _ok(world.client.post("/api/v1/emission-factors/recalculate", headers=world.alice))
    assert totals == {"matched": 1, "no_factor": 0, "no_quantity": 0, "projects": 1}
    viewer = _headers(world.provider, "viewer", "org-a")
    assert world.client.post(f"/api/v1/projects/{world.project}/carbon/recalculate", headers=viewer).status_code == 404


def test_cli_import_and_recalculate(world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world.elements(("Test concrete", {"volume_m3": 3.0}))
    csv_path = tmp_path / "factors.csv"
    csv_path.write_text(CSV)
    base = ["--database-url", world.database_url]
    assert factors_cli([*base, "import", "tenant-a", str(csv_path), "--name", "CLI factors", "--version", "1"]) == 1
    assert "--licence" in capsys.readouterr().err
    assert factors_cli([
        *base, "import", "tenant-a", str(csv_path), "--name", "CLI factors", "--version", "1",
        "--licence", "Test licence", "--commercial-use", "--recalculate",
    ]) == 0
    out = capsys.readouterr().out
    assert "Imported 2 factor(s)" in out and "1 matched" in out
    assert world.carbon()["total_kgco2e"] == pytest.approx(300.0)
    assert factors_cli([*base, "datasets", "tenant-a"]) == 0
    assert "CLI factors 1  [active, usable]" in capsys.readouterr().out
    bad = tmp_path / "bad.csv"
    bad.write_text("material_key\nx\n")
    assert factors_cli([*base, "import", "tenant-a", str(bad), "--dataset-id", "1"]) == 1
    assert factors_cli([*base, "recalculate", "tenant-a", "--project", str(world.project)]) == 0


def test_migration_clears_results_of_the_former_built_in_factors(
    empty_database: ThrowAwayDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "core"
    shutil.copytree(migrate.MIGRATIONS_ROOT / "core", directory)
    pending = directory / "0018_emission_factors.sql"
    held = tmp_path / "0018_emission_factors.sql"
    shutil.move(pending, held)
    monkeypatch.setattr(migrate, "MIGRATION_SOURCES", (MigrationSource("core", directory),))
    upgrade(empty_database.owner_url)

    with get_connection(empty_database.app_url) as conn:
        tenant_id = conn.execute("SELECT id FROM tenant_lookup_by_slug('default')").fetchone()["id"]
        tenant = TenantContext(tenant_id, "default", all_projects="test")
        with tenant_tx(conn, tenant):
            project = create_project(conn, name="Legacy")
            conn.execute(
                "INSERT INTO carbon_reports (project_id, material, volume_m3, carbon_kgco2e, factor_source) "
                "VALUES (%s, 'Concrete', 2.0, 768.0, 'generic_ifc_factor')",
                (project,),
            )
            create_chunk(
                conn, project, None, "ifc",
                "IfcWall 'W' on L1. Materials: Concrete. Quantities: volume 2.000 m3, area 1.000 m2. "
                "Estimated embodied carbon (A1-A3): 768.00 kgCO2e.",
                metadata={"carbon_kgco2e": 768.0, "volume_m3": 2.0},
            )

    shutil.move(held, pending)
    upgrade(empty_database.owner_url)
    with get_connection(empty_database.app_url) as conn, tenant_tx(conn, tenant):
        row = conn.execute("SELECT status, carbon_kgco2e, factor_source, volume_m3 FROM carbon_reports").fetchone()
        chunk = conn.execute("SELECT text, metadata FROM chunks").fetchone()
    assert (row["status"], row["carbon_kgco2e"], row["factor_source"], row["volume_m3"]) == ("pending", None, None, 2.0)
    assert "carbon" not in chunk["text"].lower() and chunk["text"].endswith("area 1.000 m2.")
    assert chunk["metadata"] == {"volume_m3": 2.0}
