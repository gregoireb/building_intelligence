"""Integration tests for FastAPI routes."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient


@pytest.mark.asyncio
async def test_projects_crud_and_file_upload(tmp_path: Path, monkeypatch) -> None:
    """Exercise core project CRUD and file upload endpoints."""
    db_path = tmp_path / "api.sqlite3"
    files_root = tmp_path / "projects"
    files_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr("backend.core.paths.DB_PATH", db_path)
    monkeypatch.setattr("backend.db.database.DB_PATH", db_path)
    monkeypatch.setattr("backend.core.paths.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.db.database.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.core.storage.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.main.load_model", lambda: None)

    from backend.db.database import get_connection, init_db
    from backend.main import app

    conn = get_connection()
    try:
        init_db(conn)
    finally:
        conn.close()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        create_resp = await client.post(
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

        list_resp = await client.get("/api/v1/projects")
        assert list_resp.status_code == 200
        assert any(int(item["id"]) == project_id for item in list_resp.json())

        detail_resp = await client.get(f"/api/v1/projects/{project_id}")
        assert detail_resp.status_code == 200
        assert int(detail_resp.json()["id"]) == project_id

        upload_resp = await client.post(
            f"/api/v1/projects/{project_id}/files",
            files={"uploaded_file": ("sample.txt", b"simple text file", "text/plain")},
        )
        assert upload_resp.status_code == 201
        file_payload = upload_resp.json()
        assert int(file_payload["project_id"]) == project_id
        assert file_payload["filename"] == "sample.txt"

        files_resp = await client.get(f"/api/v1/projects/{project_id}/files")
        assert files_resp.status_code == 200
        assert any(item["filename"] == "sample.txt" for item in files_resp.json())

        delete_resp = await client.delete(f"/api/v1/projects/{project_id}")
        assert delete_resp.status_code == 204

        missing_resp = await client.get(f"/api/v1/projects/{project_id}")
        assert missing_resp.status_code == 404
