"""Integration tests for FastAPI routes."""

from __future__ import annotations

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
