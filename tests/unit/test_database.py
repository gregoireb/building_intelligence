"""Unit tests for PostgreSQL schema initialization and database helpers."""

from __future__ import annotations

import psycopg
import pytest

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.database import (
    TABLE_NAMES,
    create_carbon_report,
    create_chat_message,
    create_chunk,
    create_file,
    create_pipeline_run,
    create_project,
    get_chunk_embedding,
    get_project,
    list_carbon_reports,
    list_chat_messages,
    list_chunks,
    list_files,
    list_pipeline_runs,
    list_projects,
    search_similar_chunks,
    upsert_chunk_embedding,
)
from backend.db.tenancy import tenant_tx


def test_migrations_create_all_tables(connection) -> None:
    """Ensure the migrations create every required table."""
    rows = connection.execute(
        # pg_class: information_schema hides the credential tables the app role cannot access.
        "SELECT relname AS table_name FROM pg_class "
        "WHERE relnamespace = to_regnamespace(current_schema()) AND relkind IN ('r', 'p')"
    ).fetchall()
    names = {row["table_name"] for row in rows}

    for table_name in TABLE_NAMES:
        assert table_name in names


def test_insert_and_read_helpers(tenant_connection, default_tenant) -> None:
    """Ensure helper functions can insert and read basic records."""
    connection = tenant_connection
    project_id = create_project(
        connection=connection,
        name="Project A",
        description="Pilot",
        address="1 Main Street",
    )
    project = get_project(connection, project_id)
    projects = list_projects(connection)
    assert project is not None
    assert project["id"] == project_id
    assert projects[0]["id"] == project_id
    owner = connection.execute("SELECT tenant_id FROM projects WHERE id = %s", (project_id,)).fetchone()
    assert owner["tenant_id"] == default_tenant.tenant_id

    file_id = create_file(
        connection=connection,
        project_id=project_id,
        filename="report.pdf",
        file_type="pdf",
        file_path="data/projects/1/files/report.pdf",
        status="uploaded",
    )
    files = list_files(connection, project_id)
    assert len(files) == 1
    assert files[0]["id"] == file_id

    chunk_id = create_chunk(
        connection=connection,
        project_id=project_id,
        file_id=file_id,
        source_type="pdf",
        text="Crack detected in beam B2.",
        metadata={"page": 2, "label": "crack"},
    )
    chunks = list_chunks(connection, project_id)
    assert len(chunks) == 1
    assert chunks[0]["id"] == chunk_id
    assert chunks[0]["metadata"]["page"] == 2

    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    embedding = [0.01] * embedding_dim
    upsert_chunk_embedding(connection, chunk_id, embedding)
    stored_embedding = get_chunk_embedding(connection, chunk_id)
    assert stored_embedding is not None
    assert len(stored_embedding) == embedding_dim
    assert stored_embedding[0] == pytest.approx(0.01)

    message_id = create_chat_message(
        connection=connection,
        project_id=project_id,
        role="assistant",
        content="A crack is present in beam B2.",
        sources=[{"chunk_id": chunk_id}],
    )
    messages = list_chat_messages(connection, project_id)
    assert len(messages) == 1
    assert messages[0]["id"] == message_id
    assert messages[0]["sources"][0]["chunk_id"] == chunk_id

    carbon_id = create_carbon_report(
        connection=connection,
        project_id=project_id,
        file_id=file_id,
        material="concrete",
        volume_m3=14.2,
        element_guid="guid-1",
        ifc_type="IfcWall",
    )
    carbon_reports = list_carbon_reports(connection, project_id)
    assert len(carbon_reports) == 1
    assert carbon_reports[0]["id"] == carbon_id
    # Quantities only: no factor is built in, carbon is computed from the tenant's library.
    assert (carbon_reports[0]["status"], carbon_reports[0]["carbon_kgco2e"]) == ("pending", None)

    run_id = create_pipeline_run(
        connection=connection,
        project_id=project_id,
        file_id=file_id,
        status="success",
        chunk_count=1,
        duration_ms=321,
    )
    runs = list_pipeline_runs(connection, project_id)
    assert len(runs) == 1
    assert runs[0]["id"] == run_id
    assert runs[0]["status"] == "success"


def test_embedding_dimension_validation(tenant_connection) -> None:
    """Ensure invalid embedding dimensions are rejected."""
    connection = tenant_connection
    project_id = create_project(connection=connection, name="Project B")
    chunk_id = create_chunk(
        connection=connection,
        project_id=project_id,
        file_id=None,
        source_type="pdf",
        text="Content",
    )

    with pytest.raises(ValueError):
        upsert_chunk_embedding(connection, chunk_id, [0.1, 0.2, 0.3])


def test_embedding_denormalizes_tenant_and_project(tenant_connection, default_tenant) -> None:
    connection = tenant_connection
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    project_id = create_project(connection=connection, name="Denormalized")
    chunk_id = create_chunk(connection, project_id, None, "pdf", "text")
    upsert_chunk_embedding(connection, chunk_id, [0.5] * embedding_dim)

    row = connection.execute(
        "SELECT tenant_id, project_id FROM chunk_embeddings WHERE chunk_id = %s", (chunk_id,)
    ).fetchone()
    assert (row["tenant_id"], row["project_id"]) == (default_tenant.tenant_id, project_id)
    with pytest.raises(ValueError, match="not found"):
        upsert_chunk_embedding(connection, chunk_id + 1000, [0.5] * embedding_dim)
    # The composite foreign key keeps the denormalized project consistent with the chunk.
    other_project = create_project(connection=connection, name="Other")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        connection.execute(
            "UPDATE chunk_embeddings SET project_id = %s WHERE chunk_id = %s", (other_project, chunk_id)
        )


def test_search_similar_chunks_orders_by_cosine_distance(tenant_connection, default_tenant) -> None:
    """The nearest vector must come first and deleting a chunk must cascade to its vector."""
    connection = tenant_connection
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    project_id = create_project(connection=connection, name="Vector project")
    near_id = create_chunk(connection, project_id, None, "pdf", "near")
    far_id = create_chunk(connection, project_id, None, "pdf", "far")
    upsert_chunk_embedding(connection, near_id, [1.0] + [0.0] * (embedding_dim - 1))
    upsert_chunk_embedding(connection, far_id, [0.0, 1.0] + [0.0] * (embedding_dim - 2))

    with tenant_tx(connection, default_tenant):
        results = search_similar_chunks(connection, project_id, [1.0] + [0.0] * (embedding_dim - 1), limit=2)
        iterative = connection.execute("SHOW hnsw.iterative_scan").fetchone()["hnsw.iterative_scan"]
    assert [row["id"] for row in results] == [near_id, far_id]
    assert results[0]["distance"] == pytest.approx(0.0)
    assert iterative == settings.VECTOR_HNSW_ITERATIVE_SCAN

    with pytest.raises(RuntimeError, match="inside a transaction"):
        search_similar_chunks(connection, project_id, [1.0] + [0.0] * (embedding_dim - 1), limit=2)

    connection.execute("DELETE FROM chunks WHERE id = %s", (near_id,))
    assert get_chunk_embedding(connection, near_id) is None
