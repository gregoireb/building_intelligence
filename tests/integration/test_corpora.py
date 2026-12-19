"""Tenant-scoped licensed corpora (ticket #85, ADR 0001 "Licensed corpora").

- API: corpus CRUD with licence metadata, documents (upload, ingestion, delete), project
  enablement, RBAC (`corpora.manage`, `corpora.enable_for_project`), module gating, audit.
- Retrieval: `vector_search` and the grounded fallback search the corpora enabled for the
  project (licence not expired, module on), and cite them with corpus name and licence.
- Isolation (ADR 0001 test 7, licensed-corpus canary): tenant B's corpus never reaches tenant A,
  through the API, the agent tools or a forged corpus id; B's own project without the corpus
  enabled does not retrieve it either.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import fitz
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from backend.core.config import settings
from backend.core.rbac import ProjectRole
from backend.db.corpora import search_similar_corpus_chunks, searchable_corpus_ids
from backend.db.database import get_connection
from backend.db.memberships import add_project_member
from backend.db.tenancy import TenantContext, tenant_tx
from backend.main import app
from backend.rag import chain as chain_module
from backend.rag.embedder import embed_text
from backend.rag.tooling import search_project_chunks
from tests.conftest import ADMIN_ROLE, FakeOIDCProvider, SeededTenants

CANARY = "CANARY-CORPUS-B-7d41c2"
NORM_TEXT = "Eurocode 2 clause 7.3: crack width limit wk max 0.3 mm for reinforced concrete exposure class XC3."


def _pdf_bytes(text: str) -> bytes:
    document = fitz.open()
    page = document.new_page()
    page.insert_textbox(fitz.Rect(36, 36, page.rect.width - 36, page.rect.height - 36), text)
    data = document.tobytes()
    document.close()
    return data


def _headers(provider: FakeOIDCProvider, sub: str, tid: str, roles: list[str] | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {provider.token(sub=sub, tid=tid, roles=roles or [])}"}


def _ok(response) -> Any:  # noqa: ANN001
    assert response.status_code < 400, (response.request.method, str(response.request.url), response.text)
    return response.json() if response.content else None


class World:
    def __init__(self, client: TestClient, provider: FakeOIDCProvider, tenants: SeededTenants, database_url: str):
        self.client, self.provider, self.tenants, self.database_url = client, provider, tenants, database_url
        self.alice = _headers(provider, "alice", "org-a", [ADMIN_ROLE])
        self.bob = _headers(provider, "bob", "org-b", [ADMIN_ROLE])
        for admin in (self.alice, self.bob):
            _ok(client.put("/api/v1/admin/modules/corpora", json={"enabled": True}, headers=admin))
        self.project_a = _ok(client.post("/api/v1/projects", json={"name": "A"}, headers=self.alice))["id"]
        self.project_b = _ok(client.post("/api/v1/projects", json={"name": "B"}, headers=self.bob))["id"]
        self.other_b = _ok(client.post("/api/v1/projects", json={"name": "B other"}, headers=self.bob))["id"]

    def user(self, sub: str, tid: str = "org-a") -> tuple[dict[str, str], uuid.UUID]:
        headers = _headers(self.provider, sub, tid)
        return headers, uuid.UUID(_ok(self.client.get("/api/v1/me/access", headers=headers))["user_id"])

    def grant(self, tenant: TenantContext, project: int, user_id: uuid.UUID, role: ProjectRole) -> None:
        with get_connection(self.database_url) as conn, tenant_tx(conn, tenant):
            add_project_member(conn, project, user_id, role)

    def corpus(self, headers: dict[str, str], name: str, **extra: Any) -> dict[str, Any]:
        return _ok(self.client.post("/api/v1/corpora", json={"name": name, "licence_name": f"{name} licence", **extra}, headers=headers))

    def upload(self, headers: dict[str, str], corpus_id: int, text: str, filename: str = "norm.pdf") -> dict[str, Any]:
        files = {"uploaded_file": (filename, _pdf_bytes(text), "application/pdf")}
        return _ok(self.client.post(f"/api/v1/corpora/{corpus_id}/files", files=files, headers=headers))


@pytest.fixture()
def world(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider, monkeypatch) -> World:  # noqa: ANN001
    monkeypatch.setattr("backend.modules.cadastre.hooks.ingest_project_address", lambda **_kw: {"status": "skipped"})
    with TestClient(app) as client:
        yield World(client, oidc_provider, two_tenants, database_url)


def _tool_output(world: World, tenant: TenantContext, project_id: int, query: str) -> dict[str, Any]:
    with get_connection(world.database_url) as conn:
        tools = {tool.name: tool for tool in chain_module._build_tools(conn, tenant, project_id)}
        return json.loads(tools["vector_search"].invoke({"query": query}))


# --------------------------------------------------------------------------- API


def test_corpus_crud_licence_metadata_and_audit(world: World) -> None:
    client, alice = world.client, world.alice
    expires = (datetime.now(timezone.utc) + timedelta(days=365)).isoformat()
    created = world.corpus(alice, "Eurocodes", licensor="AFNOR", licence_expires_at=expires, licence_notes="Seat 3/5")
    assert created["licence_name"] == "Eurocodes licence" and created["licensor"] == "AFNOR"
    assert created["licence_active"] is True and created["file_count"] == 0 and created["project_count"] == 0

    duplicate = client.post("/api/v1/corpora", json={"name": " eurocodes ", "licence_name": "x"}, headers=alice)
    assert duplicate.status_code == 409
    assert client.post("/api/v1/corpora", json={"name": "", "licence_name": "x"}, headers=alice).status_code == 422
    assert client.post("/api/v1/corpora", json={"name": "No licence"}, headers=alice).status_code == 422

    corpus_id = created["id"]
    updated = _ok(client.patch(f"/api/v1/corpora/{corpus_id}", json={"licence_notes": "Renewed", "licensor": None}, headers=alice))
    assert updated["licence_notes"] == "Renewed" and updated["licensor"] is None
    assert client.patch(f"/api/v1/corpora/{corpus_id}", json={"name": None}, headers=alice).status_code == 422
    assert [c["name"] for c in _ok(client.get("/api/v1/corpora", headers=alice))] == ["Eurocodes"]
    assert _ok(client.get(f"/api/v1/corpora/{corpus_id}", headers=alice))["licence_notes"] == "Renewed"

    assert client.delete(f"/api/v1/corpora/{corpus_id}", headers=alice).status_code == 204
    assert client.get(f"/api/v1/corpora/{corpus_id}", headers=alice).status_code == 404
    events = _ok(client.get("/api/v1/admin/audit-events", headers=alice))
    ops = [e["details"].get("op") for e in events if e["action"] == "corpora.manage" and e["outcome"] == "allowed"]
    assert sorted(ops) == ["create", "delete", "update"]


def test_module_disabled_hides_routes_and_retrieval(world: World) -> None:
    client, alice = world.client, world.alice
    corpus = world.corpus(alice, "DTU")
    world.upload(alice, corpus["id"], NORM_TEXT)
    _ok(client.put(f"/api/v1/projects/{world.project_a}/corpora/{corpus['id']}", headers=alice))
    assert _tool_output(world, world.tenants.a, world.project_a, "crack width limit")["sources"]

    _ok(client.put("/api/v1/admin/modules/corpora", json={"enabled": False}, headers=alice))
    assert client.get("/api/v1/corpora", headers=alice).status_code == 404
    assert client.get(f"/api/v1/projects/{world.project_a}/corpora", headers=alice).status_code == 404
    assert _tool_output(world, world.tenants.a, world.project_a, "crack width limit")["sources"] == []

    _ok(client.put("/api/v1/admin/modules/corpora", json={"enabled": True}, headers=alice))
    assert [c["id"] for c in _ok(client.get("/api/v1/corpora", headers=alice))] == [corpus["id"]]  # data kept


def test_rbac_manage_and_enable_for_project(world: World) -> None:
    client, alice, tenant_a = world.client, world.alice, world.tenants.a
    corpus = world.corpus(alice, "DIN")
    other = world.corpus(alice, "Label referential")
    pm, pm_id = world.user("pm")
    inspector, inspector_id = world.user("inspector")
    viewer, viewer_id = world.user("viewer")
    world.grant(tenant_a, world.project_a, pm_id, ProjectRole.PROJECT_MANAGER)
    world.grant(tenant_a, world.project_a, inspector_id, ProjectRole.INSPECTOR)
    world.grant(tenant_a, world.project_a, viewer_id, ProjectRole.VIEWER)
    base = f"/api/v1/projects/{world.project_a}/corpora"

    # Only tenant admins manage corpora.
    for headers in (pm, inspector, viewer):
        assert client.get("/api/v1/corpora", headers=headers).status_code == 403
        assert client.post("/api/v1/corpora", json={"name": "x", "licence_name": "x"}, headers=headers).status_code == 403
        files = {"uploaded_file": ("n.pdf", _pdf_bytes("x"), "application/pdf")}
        assert client.post(f"/api/v1/corpora/{corpus['id']}/files", files=files, headers=headers).status_code == 403

    # Project managers enable / disable; inspectors and viewers cannot.
    enabled = _ok(client.put(f"{base}/{corpus['id']}", headers=pm))
    assert enabled["enabled"] is True and "licence_notes" not in enabled
    _ok(client.put(f"{base}/{corpus['id']}", headers=pm))  # idempotent
    for headers in (inspector, viewer):
        assert client.put(f"{base}/{other['id']}", headers=headers).status_code == 403
        assert client.delete(f"{base}/{corpus['id']}", headers=headers).status_code == 403
    assert client.put(f"{base}/999999", headers=pm).status_code == 404

    # Who can enable sees every corpus; other members only the enabled ones.
    assert {(c["name"], c["enabled"]) for c in _ok(client.get(base, headers=pm))} == {("DIN", True), ("Label referential", False)}
    assert [c["name"] for c in _ok(client.get(base, headers=viewer))] == ["DIN"]
    member, _ = world.user("outsider")
    assert client.get(base, headers=member).status_code == 404  # not a project member

    assert _ok(client.delete(f"{base}/{corpus['id']}", headers=pm))["enabled"] is False
    assert _ok(client.get(base, headers=viewer)) == []
    events = _ok(client.get("/api/v1/admin/audit-events", headers=alice))
    toggles = [
        e["details"]["enabled"] for e in events if e["action"] == "corpora.enable_for_project" and e["outcome"] == "allowed"
    ]
    assert sorted(toggles) == [False, True]  # the idempotent repeat is not audited


def test_upload_ingests_into_the_corpus_and_delete_cleans_up(world: World) -> None:
    client, alice, tenant_a = world.client, world.alice, world.tenants.a
    corpus = world.corpus(alice, "Eurocodes")
    rejected = client.post(
        f"/api/v1/corpora/{corpus['id']}/files",
        files={"uploaded_file": ("model.ifc", b"ISO-10303-21;\n", "application/octet-stream")},
        headers=alice,
    )
    assert rejected.status_code == 415  # CORPUS_UPLOAD_EXTENSIONS: PDF only by default

    uploaded = world.upload(alice, corpus["id"], NORM_TEXT, filename="../EN 1992-1-1.pdf")
    assert uploaded["filename"] == "EN 1992-1-1.pdf" and len(uploaded["sha256"]) == 64
    (listed,) = _ok(client.get(f"/api/v1/corpora/{corpus['id']}/files", headers=alice))
    assert listed["status"] == "success" and listed["chunk_count"] >= 1 and listed["processed_at"]
    assert _ok(client.get(f"/api/v1/corpora/{corpus['id']}", headers=alice))["chunk_count"] == listed["chunk_count"]

    corpus_dir = settings.STORAGE_ROOT / "tenants" / str(tenant_a.tenant_id) / "corpora" / str(corpus["id"]) / "files"
    stored = corpus_dir / f"{uploaded['id']}_EN 1992-1-1.pdf"
    assert stored.is_file()
    with get_connection(world.database_url) as conn, tenant_tx(conn, tenant_a):
        # Corpus chunks never land in project tables.
        assert conn.execute("SELECT count(*) AS n FROM chunks").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM files").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM corpus_chunk_embeddings").fetchone()["n"] == listed["chunk_count"]

    assert client.delete(f"/api/v1/corpora/{corpus['id']}/files/{uploaded['id']}", headers=alice).status_code == 204
    assert not stored.exists()
    with get_connection(world.database_url) as conn, tenant_tx(conn, tenant_a):
        assert conn.execute("SELECT count(*) AS n FROM corpus_chunks").fetchone()["n"] == 0

    world.upload(alice, corpus["id"], NORM_TEXT)
    assert client.delete(f"/api/v1/corpora/{corpus['id']}", headers=alice).status_code == 204
    assert not corpus_dir.parent.exists()
    with get_connection(world.database_url) as conn, tenant_tx(conn, tenant_a):
        for table in ("corpus_files", "corpus_chunks", "corpus_chunk_embeddings", "project_corpora"):
            assert conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0, table  # noqa: S608


# --------------------------------------------------------------------------- retrieval


def test_vector_search_cites_enabled_corpora_only(world: World) -> None:
    client, alice, tenant_a = world.client, world.alice, world.tenants.a
    corpus = world.corpus(alice, "Eurocodes", licensor="CEN")
    world.upload(alice, corpus["id"], NORM_TEXT)
    query = "maximum crack width for reinforced concrete"

    assert _tool_output(world, tenant_a, world.project_a, query)["results"] == []  # not enabled yet
    _ok(client.put(f"/api/v1/projects/{world.project_a}/corpora/{corpus['id']}", headers=alice))
    output = _tool_output(world, tenant_a, world.project_a, query)
    result = output["results"][0]
    assert "crack width" in result["text"]
    assert result["corpus"]["corpus_name"] == "Eurocodes"
    assert result["corpus"]["licence_name"] == "Eurocodes licence" and result["corpus"]["licensor"] == "CEN"
    assert result["corpus"]["cite_as"] == "Eurocodes (licensed corpus; licence: Eurocodes licence, CEN)"
    assert output["sources"][0] == {"type": "corpus_chunk", "id": result["id"], "corpus": {
        k: v for k, v in result["corpus"].items() if k != "cite_as"
    }}

    # An expired licence stops retrieval (the corpus and its enablement are kept).
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    patched = _ok(client.patch(f"/api/v1/corpora/{corpus['id']}", json={"licence_expires_at": past}, headers=alice))
    assert patched["licence_active"] is False
    assert _tool_output(world, tenant_a, world.project_a, query)["results"] == []
    _ok(client.patch(f"/api/v1/corpora/{corpus['id']}", json={"licence_expires_at": None}, headers=alice))
    assert _tool_output(world, tenant_a, world.project_a, query)["results"]

    _ok(client.delete(f"/api/v1/projects/{world.project_a}/corpora/{corpus['id']}", headers=alice))
    assert _tool_output(world, tenant_a, world.project_a, query)["results"] == []


def test_chat_sources_and_provenance_bundle_name_the_corpus(world: World, monkeypatch) -> None:  # noqa: ANN001
    client, alice = world.client, world.alice
    corpus = world.corpus(alice, "Eurocodes", licensor="CEN")
    world.upload(alice, corpus["id"], NORM_TEXT)
    _ok(client.put(f"/api/v1/projects/{world.project_a}/corpora/{corpus['id']}", headers=alice))

    prompts: list[str] = []

    class _EchoModel:
        def invoke(self, messages):  # noqa: ANN001, ANN202
            prompts.append(" ".join(str(m.content) for m in messages))
            return AIMessage(content="Max crack width is 0.3 mm (Eurocodes, licensed corpus).")

    monkeypatch.setattr(chain_module, "get_chat_model", lambda: _EchoModel())

    def _fallback_chat(**kwargs: Any) -> dict[str, Any]:
        return chain_module._build_grounded_fallback_answer(
            kwargs["conn"], kwargs["tenant"], kwargs["project_id"], kwargs["question"]
        )

    monkeypatch.setattr("backend.api.routes.chat.run_chat_graph", _fallback_chat)
    answer = _ok(client.post(f"/api/v1/projects/{world.project_a}/chat", json={"question": "crack width limit?"}, headers=alice))
    (source,) = [s for s in answer["sources"] if s["source_type"] == "corpus_chunk"]
    assert source["corpus"]["corpus_name"] == "Eurocodes" and source["corpus"]["licence_name"] == "Eurocodes licence"
    assert "licensed corpus; licence: Eurocodes licence, CEN" in prompts[-1]

    history = _ok(client.get(f"/api/v1/projects/{world.project_a}/chat", headers=alice))
    stored = history[-1]["sources"]
    assert stored[0]["corpus"]["corpus_name"] == "Eurocodes"
    bundle = _ok(client.get(
        f"/api/v1/projects/{world.project_a}/chat/{history[-1]['id']}/provenance", headers=alice
    ))
    (entry,) = [s for s in bundle["sources"] if s.get("corpus")]
    assert entry["available"] is True and entry["text"].startswith("Eurocode 2")
    assert entry["corpus"]["corpus_name"] == "Eurocodes" and entry["file"]["filename"] == "norm.pdf"
    assert entry["file"]["sha256_source"] == "recorded_at_upload"


# --------------------------------------------------------------------------- isolation


def test_licensed_corpus_canary_never_reaches_another_tenant(world: World) -> None:
    client, alice, bob = world.client, world.alice, world.bob
    tenant_a, tenant_b = world.tenants.a, world.tenants.b
    corpus_b = world.corpus(bob, f"Norms {CANARY}", licensor=CANARY)
    world.upload(bob, corpus_b["id"], f"{NORM_TEXT} {CANARY}", filename=f"{CANARY}.pdf")
    _ok(client.put(f"/api/v1/projects/{world.project_b}/corpora/{corpus_b['id']}", headers=bob))
    corpus_a = world.corpus(alice, "Own norms")
    _ok(client.put(f"/api/v1/projects/{world.project_a}/corpora/{corpus_a['id']}", headers=alice))
    query = "crack width limit reinforced concrete"

    # B sees its corpus in its project (the checks below are not vacuous) ...
    assert CANARY in json.dumps(_tool_output(world, tenant_b, world.project_b, query))
    # ... but not in its other project, where the corpus is not enabled.
    assert CANARY not in json.dumps(_tool_output(world, tenant_b, world.other_b, query))

    # A: API with B's corpus id, enabling B's corpus on A's project, listings.
    for method, path in (
        ("GET", f"/api/v1/corpora/{corpus_b['id']}"),
        ("PATCH", f"/api/v1/corpora/{corpus_b['id']}"),
        ("GET", f"/api/v1/corpora/{corpus_b['id']}/files"),
        ("PUT", f"/api/v1/projects/{world.project_a}/corpora/{corpus_b['id']}"),
        ("DELETE", f"/api/v1/projects/{world.project_a}/corpora/{corpus_b['id']}"),
        ("PUT", f"/api/v1/projects/{world.project_b}/corpora/{corpus_b['id']}"),
    ):
        response = client.request(method, path, headers=alice, **({"json": {}} if method == "PATCH" else {}))
        assert response.status_code == 404, (method, path, response.status_code)
        assert CANARY not in response.text
    for path in ("/api/v1/corpora", f"/api/v1/projects/{world.project_a}/corpora"):
        assert CANARY not in client.get(path, headers=alice).text

    # A's agent tools, with A's project and with B's project id (simulated scoping bug).
    for project_id in (world.project_a, world.project_b):
        assert CANARY not in json.dumps(_tool_output(world, tenant_a, project_id, query))

    # Forged corpus ids in A's transaction: RLS returns nothing, the derivation ignores them.
    embedding = embed_text(query)
    with get_connection(world.database_url) as conn, tenant_tx(conn, tenant_a, read_only=True):
        assert search_similar_corpus_chunks(conn, [corpus_b["id"]], embedding, limit=10) == []
        assert searchable_corpus_ids(conn, world.project_b) == []
        rows, _ = search_project_chunks(conn, world.project_b, embedding, limit=10, include_corpora=True)
        assert rows == []
        rows, _ = search_project_chunks(conn, world.project_a, embedding, limit=10, include_corpora=True)
        assert all(CANARY not in str(row) for row in rows)
