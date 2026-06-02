"""Integration tests for FastAPI routes."""

from __future__ import annotations

from backend.db.database import create_chunk, create_pipeline_run, get_db_connection
from pathlib import Path

from fastapi.testclient import TestClient


def test_projects_first_load_persists_and_supports_crud(tmp_path: Path, monkeypatch) -> None:
    """Exercise first-load DB init, restart persistence, and core CRUD/file endpoints."""
    db_path = tmp_path / "api.sqlite3"
    files_root = tmp_path / "projects"
    files_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr("backend.core.paths.DB_PATH", db_path)
    monkeypatch.setattr("backend.db.database.DB_PATH", db_path)
    monkeypatch.setattr("backend.core.paths.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.db.database.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.core.storage.PROJECT_FILES_DIR", files_root)
    from backend.main import app
    enrichment_calls: list[tuple[int, str, bool]] = []
    embedding_calls: list[int] = []

    def _fake_ingest_project_address(project_id: int, address: str, conn, embed_vectors: bool = True) -> dict:  # noqa: ANN001
        enrichment_calls.append((project_id, address, embed_vectors))
        return {"project_id": project_id, "status": "success", "chunk_count": 1, "error_msg": "", "duration_ms": 1}

    def _fake_embed_project_address_chunks(project_id: int) -> None:
        embedding_calls.append(project_id)

    monkeypatch.setattr("backend.api.routes.projects.ingest_project_address", _fake_ingest_project_address)
    monkeypatch.setattr("backend.api.routes.projects._embed_project_address_chunks", _fake_embed_project_address_chunks)

    with TestClient(app) as client:
        # First-load regression check: startup init must create schema before first request.
        first_list_resp = client.get("/api/v1/projects")
        assert first_list_resp.status_code == 200
        assert first_list_resp.json() == []

        create_resp = client.post(
            "/api/v1/projects",
            json={
                "name": "Project API",
                "description": "integration",
                "address": "10 rue de test",
            },
        )
        assert create_resp.status_code == 201
        created = create_resp.json()
        project_id = int(created["id"])
        assert created["file_count"] == 0
        assert enrichment_calls == [(project_id, "10 rue de test", False)]
        assert embedding_calls == [project_id]

        list_resp = client.get("/api/v1/projects")
        assert list_resp.status_code == 200
        assert any(int(item["id"]) == project_id for item in list_resp.json())

        detail_resp = client.get(f"/api/v1/projects/{project_id}")
        assert detail_resp.status_code == 200
        assert int(detail_resp.json()["id"]) == project_id

        upload_resp = client.post(
            f"/api/v1/projects/{project_id}/files",
            files={"uploaded_file": ("sample.txt", b"simple text file", "text/plain")},
        )
        assert upload_resp.status_code == 201
        file_payload = upload_resp.json()
        assert int(file_payload["project_id"]) == project_id
        assert file_payload["filename"] == "sample.txt"

        files_resp = client.get(f"/api/v1/projects/{project_id}/files")
        assert files_resp.status_code == 200
        assert any(item["filename"] == "sample.txt" for item in files_resp.json())

    # Simulate service restart: project should still be visible from the same db file.
    with TestClient(app) as restarted_client:
        after_restart_resp = restarted_client.get("/api/v1/projects")
        assert after_restart_resp.status_code == 200
        assert any(int(item["id"]) == project_id for item in after_restart_resp.json())

        delete_resp = restarted_client.delete(f"/api/v1/projects/{project_id}")
        assert delete_resp.status_code == 204

        missing_resp = restarted_client.get(f"/api/v1/projects/{project_id}")
        assert missing_resp.status_code == 404


def test_cadastre_endpoint_returns_latest_geoportail_summary(tmp_path: Path, monkeypatch) -> None:
    """Expose stored Geoportail enrichment in a dedicated project cadastre endpoint."""
    db_path = tmp_path / "cadastre.sqlite3"
    files_root = tmp_path / "projects"
    files_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr("backend.core.paths.DB_PATH", db_path)
    monkeypatch.setattr("backend.db.database.DB_PATH", db_path)
    monkeypatch.setattr("backend.core.paths.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.db.database.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.core.storage.PROJECT_FILES_DIR", files_root)
    from backend.main import app

    monkeypatch.setattr(
        "backend.api.routes.projects.ingest_project_address",
        lambda *_args, **_kwargs: {"project_id": 1, "status": "success", "chunk_count": 0, "error_msg": "", "duration_ms": 1},
    )

    with TestClient(app) as client:
        create_resp = client.post(
            "/api/v1/projects",
            json={
                "name": "Cadastre Project",
                "description": "integration",
                "address": "12 rue de la Gare Luxembourg",
            },
        )
        assert create_resp.status_code == 201
        project_id = int(create_resp.json()["id"])

        conn = get_db_connection()
        try:
            create_chunk(
                connection=conn,
                project_id=project_id,
                file_id=None,
                source_type="api",
                text=(
                    "Building at 12, Avenue de la Gare 1610 Luxembourg; usage: 5025; surface: 491.0 m2; "
                    "cadastral reference: 075D00142001319; year built: unknown; "
                    "coordinates: 49.604090295, 6.133074868."
                ),
                metadata={
                    "address": "12, Avenue de la Gare 1610 Luxembourg",
                    "surface_m2": 491.0,
                    "coordinates": [6.133074868, 49.604090295],
                    "cadastral_reference": "075D00142001319",
                    "parcel_label": "Parcelle 075D00142001319",
                    "parcel_objectid": 573958,
                    "parcel_nature_code": 5025,
                    "parcel_geometry": [[[6.133, 49.604], [6.134, 49.604], [6.134, 49.605], [6.133, 49.604]]],
                },
            )
            create_pipeline_run(
                connection=conn,
                project_id=project_id,
                file_id=None,
                status="success",
                chunk_count=1,
            )
        finally:
            conn.close()

        cadastre_resp = client.get(f"/api/v1/projects/{project_id}/cadastre")
        assert cadastre_resp.status_code == 200
        payload = cadastre_resp.json()
        assert payload["project_id"] == project_id
        assert payload["status"] == "available"
        assert payload["normalized_address"] == "12, Avenue de la Gare 1610 Luxembourg"
        assert payload["cadastral_reference"] == "075D00142001319"
        assert payload["surface_m2"] == 491.0
        assert payload["coordinates"] == {"lat": 49.604090295, "lon": 6.133074868}
        assert payload["has_parcel_geometry"] is True
        assert payload["parcel_geometry"]["type"] == "Polygon"
        assert payload["parcel_geometry"]["coordinates"][0][0] == [6.133, 49.604]

        kml_resp = client.get(f"/api/v1/projects/{project_id}/cadastre/kml")
        assert kml_resp.status_code == 200
        assert "application/vnd.google-earth.kml+xml" in kml_resp.headers["content-type"]
        assert "075D00142001319.kml" in kml_resp.headers["content-disposition"]
        assert "<Polygon>" in kml_resp.text
        assert "12, Avenue de la Gare 1610 Luxembourg" in kml_resp.text
