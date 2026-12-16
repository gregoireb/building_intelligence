"""PostgreSQL database layer with pgvector integration for vector retrieval."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Sequence

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.core.paths import PROJECT_FILES_DIR

Connection = psycopg.Connection

TABLE_NAMES: tuple[str, ...] = (
    "projects",
    "files",
    "chunks",
    "chunk_embeddings",
    "chat_messages",
    "carbon_reports",
    "pipeline_runs",
)


def get_connection(database_url: str | None = None) -> Connection:
    """Open a PostgreSQL connection returning rows as dictionaries.

    Parameters:
        database_url: Optional libpq connection string. Defaults to `settings.DATABASE_URL`.

    Returns:
        A psycopg connection in autocommit mode with dict rows.

    Notes:
        Autocommit keeps each statement in its own transaction, so long-lived
        connections (background ingestion, agent tools) never sit idle in a transaction.
    """
    return psycopg.connect(
        database_url or settings.DATABASE_URL,
        autocommit=True,
        row_factory=dict_row,
    )


def get_db_connection(database_url: str | None = None) -> Connection:
    """Open a short-lived connection for one API request."""
    return get_connection(database_url=database_url)


def vector_literal(embedding: Sequence[float]) -> str:
    """Serialize a vector to pgvector's text input format (`[x1,x2,...]`)."""
    return "[" + ",".join(repr(float(value)) for value in embedding) + "]"


def json_value(value: Any, default: Any) -> Any:
    """Return a decoded JSON payload whether the driver gave a str or an object."""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except json.JSONDecodeError:
        return default


def iso_timestamp(value: Any) -> str:
    """Render a DB timestamp as an ISO-8601 string (empty string when missing)."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _existing_embedding_dimension(conn: Connection) -> int | None:
    row = conn.execute(
        """
        SELECT a.atttypmod AS dim
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        WHERE c.relname = 'chunk_embeddings'
          AND c.relnamespace = to_regnamespace(current_schema())
          AND a.attname = 'embedding'
        """
    ).fetchone()
    return int(row["dim"]) if row else None


def init_db(connection: Connection | None = None) -> None:
    """Create the pgvector extension, tables and indexes when absent.

    Raises:
        RuntimeError: when the stored vector dimension does not match the configured
            embedding model (the embeddings table must be rebuilt after a model change).
    """
    PROJECT_FILES_DIR.mkdir(parents=True, exist_ok=True)

    should_close = connection is None
    conn = connection or get_connection()
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)

    try:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS projects (
                id BIGSERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                address TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE TABLE IF NOT EXISTS files (
                id BIGSERIAL PRIMARY KEY,
                project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE TABLE IF NOT EXISTS chunks (
                id BIGSERIAL PRIMARY KEY,
                project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                file_id BIGINT REFERENCES files(id) ON DELETE SET NULL,
                source_type TEXT NOT NULL,
                text TEXT NOT NULL,
                metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE TABLE IF NOT EXISTS chunk_embeddings (
                chunk_id BIGINT PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
                embedding vector({embedding_dim}) NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id BIGSERIAL PRIMARY KEY,
                project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                sources JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE TABLE IF NOT EXISTS carbon_reports (
                id BIGSERIAL PRIMARY KEY,
                project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                file_id BIGINT REFERENCES files(id) ON DELETE SET NULL,
                material TEXT NOT NULL,
                volume_m3 DOUBLE PRECISION NOT NULL,
                carbon_kgco2e DOUBLE PRECISION NOT NULL,
                factor_source TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pipeline_runs (
                id BIGSERIAL PRIMARY KEY,
                project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                file_id BIGINT REFERENCES files(id) ON DELETE SET NULL,
                status TEXT NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                error_msg TEXT,
                duration_ms INTEGER,
                run_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            -- Additive migration: AI provenance metadata (EU AI Act Art. 50).
            ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS provenance JSONB;

            CREATE INDEX IF NOT EXISTS idx_files_project_id ON files(project_id);
            CREATE INDEX IF NOT EXISTS idx_chunks_project_id ON chunks(project_id);
            CREATE INDEX IF NOT EXISTS idx_chunks_file_id ON chunks(file_id);
            CREATE INDEX IF NOT EXISTS idx_chat_messages_project_id ON chat_messages(project_id);
            CREATE INDEX IF NOT EXISTS idx_carbon_reports_project_id ON carbon_reports(project_id);
            CREATE INDEX IF NOT EXISTS idx_pipeline_runs_project_id ON pipeline_runs(project_id);
            CREATE INDEX IF NOT EXISTS idx_chunk_embeddings_hnsw
                ON chunk_embeddings USING hnsw (embedding vector_cosine_ops);
            """
        )

        stored_dim = _existing_embedding_dimension(conn)
        if stored_dim is not None and stored_dim != embedding_dim:
            msg = (
                f"chunk_embeddings stores {stored_dim}-dim vectors but EMBEDDING_MODEL "
                f"'{settings.EMBEDDING_MODEL}' produces {embedding_dim}. Drop the "
                "chunk_embeddings table and re-embed project chunks after changing models."
            )
            raise RuntimeError(msg)
    finally:
        if should_close:
            conn.close()


def _insert_returning_id(connection: Connection, query: str, params: Sequence[Any]) -> int:
    row = connection.execute(query + " RETURNING id", params).fetchone()
    if row is None:  # pragma: no cover - INSERT ... RETURNING always yields a row
        msg = "Insert did not return an id."
        raise RuntimeError(msg)
    return int(row["id"])


def create_project(
    connection: Connection,
    name: str,
    description: str | None = None,
    address: str | None = None,
) -> int:
    """Insert one project and return its id."""
    return _insert_returning_id(
        connection,
        "INSERT INTO projects (name, description, address) VALUES (%s, %s, %s)",
        (name, description, address),
    )


def get_project(connection: Connection, project_id: int) -> dict[str, Any] | None:
    """Read one project by id, or None when missing."""
    return connection.execute(
        "SELECT id, name, description, address, created_at FROM projects WHERE id = %s",
        (project_id,),
    ).fetchone()


def get_project_with_file_count(connection: Connection, project_id: int) -> dict[str, Any] | None:
    """Read one project by id with aggregated linked file count."""
    return connection.execute(
        """
        SELECT p.id, p.name, p.description, p.address, p.created_at, COUNT(f.id) AS file_count
        FROM projects p
        LEFT JOIN files f ON f.project_id = p.id
        WHERE p.id = %s
        GROUP BY p.id
        """,
        (project_id,),
    ).fetchone()


def list_projects(connection: Connection) -> list[dict[str, Any]]:
    """Read all projects with file counts, newest first."""
    return connection.execute(
        """
        SELECT p.id, p.name, p.description, p.address, p.created_at, COUNT(f.id) AS file_count
        FROM projects p
        LEFT JOIN files f ON f.project_id = p.id
        GROUP BY p.id
        ORDER BY p.id DESC
        """
    ).fetchall()


def create_file(
    connection: Connection,
    project_id: int,
    filename: str,
    file_type: str,
    file_path: str,
    status: str = "pending",
) -> int:
    """Insert one project file metadata row and return its id."""
    return _insert_returning_id(
        connection,
        """
        INSERT INTO files (project_id, filename, file_type, file_path, status)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (project_id, filename, file_type, file_path, status),
    )


def list_files(connection: Connection, project_id: int) -> list[dict[str, Any]]:
    """Read file metadata for a project, newest first."""
    return connection.execute(
        """
        SELECT id, project_id, filename, file_type, file_path, status, created_at
        FROM files
        WHERE project_id = %s
        ORDER BY id DESC
        """,
        (project_id,),
    ).fetchall()


def create_chunk(
    connection: Connection,
    project_id: int,
    file_id: int | None,
    source_type: str,
    text: str,
    metadata: dict[str, Any] | None = None,
) -> int:
    """Insert one extracted chunk and return its id."""
    return _insert_returning_id(
        connection,
        """
        INSERT INTO chunks (project_id, file_id, source_type, text, metadata)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (project_id, file_id, source_type, text, Jsonb(metadata or {})),
    )


def list_chunks(
    connection: Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read chunks for a project (optionally restricted to one file), in insertion order."""
    query = """
        SELECT id, project_id, file_id, source_type, text, metadata, created_at
        FROM chunks
        WHERE project_id = %s
    """
    params: list[Any] = [project_id]
    if file_id is not None:
        query += " AND file_id = %s"
        params.append(file_id)
    query += " ORDER BY id ASC"
    return connection.execute(query, params).fetchall()


def upsert_chunk_embedding(
    connection: Connection,
    chunk_id: int,
    embedding: Sequence[float],
) -> None:
    """Insert or replace the embedding vector of one chunk."""
    vector = [float(value) for value in embedding]
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    if len(vector) != embedding_dim:
        msg = f"Embedding length must be {embedding_dim}, got {len(vector)}."
        raise ValueError(msg)

    connection.execute(
        """
        INSERT INTO chunk_embeddings (chunk_id, embedding)
        VALUES (%s, %s::vector)
        ON CONFLICT (chunk_id) DO UPDATE SET embedding = EXCLUDED.embedding
        """,
        (chunk_id, vector_literal(vector)),
    )


def get_chunk_embedding(connection: Connection, chunk_id: int) -> list[float] | None:
    """Read the embedding vector of one chunk, or None when missing."""
    row = connection.execute(
        "SELECT embedding::text AS embedding FROM chunk_embeddings WHERE chunk_id = %s",
        (chunk_id,),
    ).fetchone()
    return [float(value) for value in json.loads(row["embedding"])] if row else None


def search_similar_chunks(
    connection: Connection,
    project_id: int,
    query_embedding: Sequence[float],
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return the project chunks closest to a query vector (cosine distance, ascending)."""
    return connection.execute(
        """
        SELECT c.id, c.text, c.metadata, e.embedding <=> %s::vector AS distance
        FROM chunk_embeddings e
        JOIN chunks c ON c.id = e.chunk_id
        WHERE c.project_id = %s
        ORDER BY distance ASC
        LIMIT %s
        """,
        (vector_literal(query_embedding), project_id, int(limit)),
    ).fetchall()


def create_chat_message(
    connection: Connection,
    project_id: int,
    role: str,
    content: str,
    sources: list[dict[str, Any]] | None = None,
    provenance: dict[str, Any] | None = None,
) -> int:
    """Insert one chat message and return its id.

    `provenance` carries the AI-generation metadata of assistant messages (None for user input).
    """
    return _insert_returning_id(
        connection,
        """
        INSERT INTO chat_messages (project_id, role, content, sources, provenance)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (
            project_id,
            role,
            content,
            Jsonb(sources or []),
            Jsonb(provenance) if provenance is not None else None,
        ),
    )


def list_chat_messages(connection: Connection, project_id: int) -> list[dict[str, Any]]:
    """Read chat messages for a project, oldest to newest."""
    return connection.execute(
        """
        SELECT id, project_id, role, content, sources, provenance, created_at
        FROM chat_messages
        WHERE project_id = %s
        ORDER BY id ASC
        """,
        (project_id,),
    ).fetchall()


def create_carbon_report(
    connection: Connection,
    project_id: int,
    file_id: int | None,
    material: str,
    volume_m3: float,
    carbon_kgco2e: float,
    factor_source: str,
) -> int:
    """Insert one carbon report line and return its id."""
    return _insert_returning_id(
        connection,
        """
        INSERT INTO carbon_reports (
            project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source),
    )


def list_carbon_reports(
    connection: Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read carbon reports for a project (optionally filtered by file), in insertion order."""
    query = """
        SELECT id, project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source
        FROM carbon_reports
        WHERE project_id = %s
    """
    params: list[Any] = [project_id]
    if file_id is not None:
        query += " AND file_id = %s"
        params.append(file_id)
    query += " ORDER BY id ASC"
    return connection.execute(query, params).fetchall()


def create_pipeline_run(
    connection: Connection,
    project_id: int,
    file_id: int | None,
    status: str,
    chunk_count: int = 0,
    error_msg: str | None = None,
    duration_ms: int | None = None,
) -> int:
    """Insert one pipeline run audit record and return its id."""
    return _insert_returning_id(
        connection,
        """
        INSERT INTO pipeline_runs (
            project_id, file_id, status, chunk_count, error_msg, duration_ms
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (project_id, file_id, status, chunk_count, error_msg, duration_ms),
    )


def list_pipeline_runs(
    connection: Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read pipeline run history for a project (optionally filtered by file), newest first."""
    query = """
        SELECT id, project_id, file_id, status, chunk_count, error_msg, duration_ms, run_at
        FROM pipeline_runs
        WHERE project_id = %s
    """
    params: list[Any] = [project_id]
    if file_id is not None:
        query += " AND file_id = %s"
        params.append(file_id)
    query += " ORDER BY id DESC"
    return connection.execute(query, params).fetchall()
