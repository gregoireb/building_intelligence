"""Integration tests for AI provenance on chat answers, history and export (EU AI Act Art. 50)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.core.config import settings
from backend.db.database import create_chat_message, get_db_connection


def _client(tmp_path: Path, monkeypatch) -> TestClient:  # noqa: ANN001
    files_root = tmp_path / "projects"
    files_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("backend.core.paths.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.db.bootstrap.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr("backend.core.storage.PROJECT_FILES_DIR", files_root)
    monkeypatch.setattr(
        "backend.api.routes.chat.run_chat_graph",
        lambda **_kwargs: {
            "route": "vector_search",
            "response": "Corrosion was observed on level 2.",
            "sources": [{"type": "chunk", "id": 1, "source_type": "pdf", "text": "corrosion", "distance": 0.1}],
        },
    )
    from backend.main import app

    return TestClient(app)


def _create_project(client: TestClient) -> int:
    resp = client.post("/api/v1/projects", json={"name": "Provenance Project"})
    assert resp.status_code == 201
    return int(resp.json()["id"])


def _assert_current_provenance(provenance: dict) -> None:
    assert provenance["ai_generated"] is True
    assert provenance["generated_by"] == {"provider": settings.LLM_PROVIDER, "model": settings.LLM_MODEL}
    assert provenance["generated_at"]
    assert provenance["system"] == settings.APP_NAME
    assert provenance["system_version"] == settings.APP_VERSION


def test_chat_answer_and_history_carry_ai_provenance(tmp_path: Path, monkeypatch, database_url: str) -> None:
    with _client(tmp_path, monkeypatch) as client:
        project_id = _create_project(client)

        answer_resp = client.post(f"/api/v1/projects/{project_id}/chat", json={"question": "Any corrosion?"})
        assert answer_resp.status_code == 200
        answer = answer_resp.json()
        _assert_current_provenance(answer["provenance"])

        history_resp = client.get(f"/api/v1/projects/{project_id}/chat")
        assert history_resp.status_code == 200
        user_msg, assistant_msg = history_resp.json()
        assert user_msg["role"] == "user"
        assert user_msg["provenance"] is None
        assert assistant_msg["role"] == "assistant"
        # The persisted record is the one returned at generation time.
        assert assistant_msg["provenance"] == answer["provenance"]


def test_legacy_assistant_messages_are_marked_ai_generated(tmp_path: Path, monkeypatch, database_url: str) -> None:
    with _client(tmp_path, monkeypatch) as client:
        project_id = _create_project(client)
        conn = get_db_connection()
        try:
            create_chat_message(conn, project_id=project_id, role="assistant", content="Old answer")
        finally:
            conn.close()

        (legacy,) = client.get(f"/api/v1/projects/{project_id}/chat").json()
        assert legacy["provenance"]["ai_generated"] is True
        assert legacy["provenance"]["generated_by"] is None


def test_chat_export_contains_machine_readable_markers(tmp_path: Path, monkeypatch, database_url: str) -> None:
    with _client(tmp_path, monkeypatch) as client:
        project_id = _create_project(client)
        client.post(f"/api/v1/projects/{project_id}/chat", json={"question": "Any corrosion?"})

        export_resp = client.get(f"/api/v1/projects/{project_id}/chat/export")
        assert export_resp.status_code == 200
        assert "attachment" in export_resp.headers["content-disposition"]
        assert f"project-{project_id}-chat.json" in export_resp.headers["content-disposition"]

        payload = export_resp.json()
        metadata = payload["export_metadata"]
        assert metadata["contains_ai_generated_content"] is True
        assert metadata["disclosure"]
        assert metadata["system"] == settings.APP_NAME
        assert payload["project_id"] == project_id
        assistant = [m for m in payload["messages"] if m["role"] == "assistant"]
        assert len(assistant) == 1
        _assert_current_provenance(assistant[0]["provenance"])

        assert client.get("/api/v1/projects/999999/chat/export").status_code == 404
