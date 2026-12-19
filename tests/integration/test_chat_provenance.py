"""Integration tests for AI provenance on chat answers, history and export (EU AI Act Art. 50)."""

from __future__ import annotations

import io
import json
import time
import zipfile
from hashlib import sha256
from pathlib import Path

from fastapi.testclient import TestClient

from backend.core.config import settings
from backend.db.database import create_chat_message, create_chunk, get_db_connection
from backend.db.tenancy import tenant_tx


def _client(tmp_path: Path, monkeypatch) -> TestClient:  # noqa: ANN001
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
    assert provenance["reply_kind"] == "llm_answer"
    assert provenance["generated_by"]["provider"] == settings.LLM_PROVIDER
    assert provenance["generated_by"]["model"] == settings.LLM_MODEL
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


def test_legacy_assistant_messages_are_marked_ai_generated(
    tmp_path: Path, monkeypatch, database_url: str, default_tenant
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        project_id = _create_project(client)
        conn = get_db_connection()
        try:
            with tenant_tx(conn, default_tenant):
                create_chat_message(conn, project_id=project_id, role="assistant", content="Old answer")
        finally:
            conn.close()

        # Messages stored before per-user threads have no author: only `scope=all` shows them.
        assert client.get(f"/api/v1/projects/{project_id}/chat").json() == []
        (legacy,) = client.get(f"/api/v1/projects/{project_id}/chat", params={"scope": "all"}).json()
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


# --------------------------------------------------------------------------- non-LLM replies (#202)


def test_canned_reply_is_not_marked_ai_generated(tmp_path: Path, monkeypatch, database_url: str) -> None:
    monkeypatch.setattr(
        "backend.api.routes.chat.run_chat_graph",
        lambda **_kwargs: {
            "route": "grounded_fallback",
            "response": "I could not find enough project data to answer this question confidently.",
            "sources": [],
            "generation": {"reply_kind": "canned", "llm_calls": 1, "models_reported": ["m-1"]},
        },
    )
    from backend.main import app

    with TestClient(app) as client:
        project_id = _create_project(client)
        answer = client.post(f"/api/v1/projects/{project_id}/chat", json={"question": "Anything?"}).json()
        assert answer["provenance"]["ai_generated"] is False
        assert answer["provenance"]["reply_kind"] == "canned"
        assert answer["provenance"]["generated_by"] is None

        export = client.get(f"/api/v1/projects/{project_id}/chat/export").json()
        assert export["export_metadata"]["contains_ai_generated_content"] is False


def test_failed_requests_store_an_error_reply_not_marked_ai_generated(
    tmp_path: Path, monkeypatch, database_url: str
) -> None:
    def _boom(**_kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr("backend.api.routes.chat.run_chat_graph", _boom)
    from backend.main import app

    with TestClient(app, raise_server_exceptions=False) as client:
        project_id = _create_project(client)
        assert client.post(f"/api/v1/projects/{project_id}/chat", json={"question": "Q?"}).status_code == 500

        def _slow(**_kwargs):
            time.sleep(0.5)
            return {"route": "vector_search", "response": "late", "sources": []}

        monkeypatch.setattr("backend.api.routes.chat.run_chat_graph", _slow)
        monkeypatch.setattr(settings, "CHAT_TIMEOUT_SECONDS", 0.05)
        assert client.post(f"/api/v1/projects/{project_id}/chat", json={"question": "Q2?"}).status_code == 504

        history = client.get(f"/api/v1/projects/{project_id}/chat").json()
        replies = [m for m in history if m["role"] == "assistant"]
        assert [r["provenance"]["error"] for r in replies] == ["internal_error", "timeout"]
        assert all(r["provenance"]["ai_generated"] is False for r in replies)
        assert all(r["provenance"]["reply_kind"] == "error" for r in replies)


# --------------------------------------------------------------------------- provenance bundle (#86)

PDF_BYTES = b"%PDF-1.4\n% provenance bundle test\n"
CHUNK_TEXT = "Corrosion observed on the level 2 steel beams."


def _bundle_world(monkeypatch, default_tenant) -> tuple[TestClient, int, int, int]:  # noqa: ANN001
    """Client, project id, file id and chunk id; the fake agent cites that chunk."""

    async def _no_ingestion(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr("backend.api.routes.files._run_ingestion_task", _no_ingestion)
    from backend.main import app

    client = TestClient(app)
    project_id = _create_project(client)
    upload = client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"uploaded_file": ("inspection.pdf", PDF_BYTES, "application/pdf")},
    )
    assert upload.status_code == 201, upload.text
    file_id = int(upload.json()["id"])
    conn = get_db_connection()
    try:
        with tenant_tx(conn, default_tenant):
            chunk_id = create_chunk(conn, project_id, file_id, "pdf", CHUNK_TEXT, metadata={"page": 4})
    finally:
        conn.close()

    monkeypatch.setattr(
        "backend.api.routes.chat.run_chat_graph",
        lambda **_kwargs: {
            "route": "vector_search",
            "response": "Corrosion was observed on level 2 (page 4).",
            "sources": [{"type": "chunk", "id": chunk_id}, {"type": "sql_metrics", "project_id": project_id}],
            "generation": {
                "reply_kind": "llm_answer",
                "models_reported": ["mistral-large-2411"],
                "llm_calls": 2,
                "tool_calls": [{"name": "vector_search", "args": {"query": "corrosion"}}],
                "retrieved_chunks": [{"id": chunk_id, "sha256": sha256(CHUNK_TEXT.encode()).hexdigest(), "distance": 0.1}],
                "prompts": [{"template": "agent_system", "version": "agent-v1", "sha256": "0" * 64}],
            },
        },
    )
    return client, project_id, file_id, chunk_id


def _answer_id(client: TestClient, project_id: int) -> int:
    client.post(f"/api/v1/projects/{project_id}/chat", json={"question": "Any corrosion?"})
    history = client.get(f"/api/v1/projects/{project_id}/chat").json()
    return next(m["id"] for m in history if m["role"] == "assistant")


def test_provenance_bundle_json(monkeypatch, database_url: str, default_tenant) -> None:
    client, project_id, file_id, chunk_id = _bundle_world(monkeypatch, default_tenant)
    with client:
        message_id = _answer_id(client, project_id)
        resp = client.get(f"/api/v1/projects/{project_id}/chat/{message_id}/provenance")
        assert resp.status_code == 200, resp.text
        assert f"project-{project_id}-answer-{message_id}-provenance.json" in resp.headers["content-disposition"]
        bundle = resp.json()

        metadata = bundle["bundle_metadata"]
        assert metadata["format"] == "building-intelligence/answer-provenance"
        assert metadata["contains_ai_generated_content"] is True
        assert metadata["system"] == settings.APP_NAME
        assert bundle["question"]["content"] == "Any corrosion?"
        assert bundle["answer"]["message_id"] == message_id
        assert bundle["answer"]["content_sha256"] == sha256(bundle["answer"]["content"].encode()).hexdigest()
        provenance = bundle["answer"]["provenance"]
        assert provenance["generated_by"]["model_version"] == "mistral-large-2411"
        assert provenance["tool_calls"] == [{"name": "vector_search", "args": {"query": "corrosion"}}]

        (source,) = bundle["sources"]
        assert source["chunk_id"] == chunk_id
        assert source["cited"] is True and source["retrieved"] is True
        assert source["page"] == 4
        assert source["text"] == CHUNK_TEXT
        assert source["unchanged_since_answer"] is True
        assert source["file"]["file_id"] == file_id
        assert source["file"]["filename"] == "inspection.pdf"
        assert source["file"]["sha256"] == sha256(PDF_BYTES).hexdigest()
        assert source["file"]["sha256_source"] == "recorded_at_upload"
        assert bundle["other_sources"] == [
            {
                "text": "",
                "source_type": "sql_metrics",
                "source_id": "unknown",
                "page": None,
                "storey": None,
                "score": None,
                "corpus": None,
            }
        ]

        # A chunk edited after the answer is flagged.
        conn = get_db_connection()
        try:
            with tenant_tx(conn, default_tenant):
                conn.execute("UPDATE chunks SET text = %s WHERE id = %s", ("Edited text.", chunk_id))
                events = conn.execute(
                    "SELECT action, resource FROM audit_events WHERE action = 'chat.provenance_export'"
                ).fetchall()
        finally:
            conn.close()
        assert [e["resource"] for e in events] == [f"project:{project_id}/chat_message:{message_id}"]
        changed = client.get(f"/api/v1/projects/{project_id}/chat/{message_id}/provenance").json()
        assert changed["sources"][0]["unchanged_since_answer"] is False


def test_provenance_bundle_zip(monkeypatch, database_url: str, default_tenant) -> None:
    client, project_id, _file_id, chunk_id = _bundle_world(monkeypatch, default_tenant)
    with client:
        message_id = _answer_id(client, project_id)
        resp = client.get(f"/api/v1/projects/{project_id}/chat/{message_id}/provenance", params={"format": "zip"})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/zip"
        archive = zipfile.ZipFile(io.BytesIO(resp.content))
        names = set(archive.namelist())
        assert {"bundle.json", "README.txt", "SHA256SUMS", f"sources/chunk-{chunk_id}.txt"} <= names
        assert CHUNK_TEXT in archive.read(f"sources/chunk-{chunk_id}.txt").decode()
        assert "AI system" in archive.read("README.txt").decode()
        sums = dict(line.split("  ")[::-1] for line in archive.read("SHA256SUMS").decode().splitlines())
        for name, digest in sums.items():
            assert sha256(archive.read(name)).hexdigest() == digest
        assert json.loads(archive.read("bundle.json"))["answer"]["message_id"] == message_id


def test_provenance_bundle_errors(monkeypatch, database_url: str, default_tenant) -> None:
    client, project_id, _file_id, _chunk_id = _bundle_world(monkeypatch, default_tenant)
    with client:
        message_id = _answer_id(client, project_id)
        base = f"/api/v1/projects/{project_id}/chat"
        assert client.get(f"{base}/999999/provenance").status_code == 404
        assert client.get(f"{base}/{message_id - 1}/provenance").status_code == 400  # the question
        assert client.get(f"{base}/{message_id}/provenance", params={"format": "pdf"}).status_code == 422
        assert client.get(f"/api/v1/projects/999999/chat/{message_id}/provenance").status_code == 404
