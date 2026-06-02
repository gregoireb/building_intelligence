"""SQLite database layer with sqlite-vec integration for vector retrieval."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Sequence

import sqlite_vec

from backend.core.embedding_constants import embedding_dimension_for_model
from backend.core.config import settings
from backend.core.paths import DB_PATH, PROJECT_FILES_DIR

TABLE_NAMES: tuple[str, ...] = (
    "projects",
    "files",
    "chunks",
    "chunk_embeddings",
    "chat_messages",
    "carbon_reports",
    "pipeline_runs",
)


def _resolve_db_path(db_path: str | Path | None) -> str:
    """Resolve and prepare a sqlite3 database path.

    Parameters:
        db_path: Optional custom path (or ':memory:'). If omitted, uses the backend default DB path.

    Returns:
        A sqlite3-compatible string path.

    Side effects:
        Creates parent directories for file-based database paths.
    """
    candidate = DB_PATH if db_path is None else db_path
    if isinstance(candidate, str) and candidate == ":memory:":
        return candidate

    resolved = Path(candidate).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return str(resolved)


def get_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Create a SQLite connection with sqlite-vec loaded and foreign keys enabled.

    Parameters:
        db_path: Optional database override path. Use ':memory:' for ephemeral tests.

    Returns:
        A configured sqlite3 connection using Row-based dict-like access.

    Side effects:
        Loads the sqlite-vec extension on the connection.
    """
    # LangChain agents may execute tools in worker threads, so chat-time reads
    # must be allowed to reuse the same SQLite connection across threads.
    connection = sqlite3.connect(_resolve_db_path(db_path), check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON;")
    connection.enable_load_extension(True)
    try:
        sqlite_vec.load(connection)
    finally:
        connection.enable_load_extension(False)
    return connection


def get_db_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Compatibility helper used by API routes for short-lived DB connections."""
    return get_connection(db_path=db_path)


def init_db(connection: sqlite3.Connection | None = None) -> None:
    """Create all required tables and indexes when absent.

    Parameters:
        connection: Optional external connection. If omitted, this function opens and closes one.

    Returns:
        None.

    Side effects:
        Creates schema objects in SQLite and ensures project file root exists on disk.
    """
    PROJECT_FILES_DIR.mkdir(parents=True, exist_ok=True)

    should_close = connection is None
    conn = connection or get_connection()

    try:
        embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT,
                address TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                source_type TEXT NOT NULL,
                text TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{{}}',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS chunk_embeddings
            USING vec0(
                chunk_id INTEGER PRIMARY KEY,
                embedding FLOAT[{embedding_dim}]
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                sources TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS carbon_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                material TEXT NOT NULL,
                volume_m3 REAL NOT NULL,
                carbon_kgco2e REAL NOT NULL,
                factor_source TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pipeline_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                status TEXT NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                error_msg TEXT,
                duration_ms INTEGER,
                run_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_files_project_id ON files(project_id);
            CREATE INDEX IF NOT EXISTS idx_chunks_project_id ON chunks(project_id);
            CREATE INDEX IF NOT EXISTS idx_chunks_file_id ON chunks(file_id);
            CREATE INDEX IF NOT EXISTS idx_chat_messages_project_id ON chat_messages(project_id);
            CREATE INDEX IF NOT EXISTS idx_carbon_reports_project_id ON carbon_reports(project_id);
            CREATE INDEX IF NOT EXISTS idx_pipeline_runs_project_id ON pipeline_runs(project_id);
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if should_close:
            conn.close()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert sqlite rows to plain Python dictionaries.

    Parameters:
        row: A sqlite3.Row result instance.

    Returns:
        A dictionary with identical keys and values.

    Side effects:
        None.
    """
    return dict(row)


def create_project(
    connection: sqlite3.Connection,
    name: str,
    description: str | None = None,
    address: str | None = None,
) -> int:
    """Insert one project.

    Parameters:
        connection: Active SQLite connection.
        name: Project name.
        description: Optional description text.
        address: Optional building/site address.

    Returns:
        The inserted project id.

    Side effects:
        Inserts into `projects` and commits.
    """
    cursor = connection.execute(
        "INSERT INTO projects (name, description, address) VALUES (?, ?, ?)",
        (name, description, address),
    )
    connection.commit()
    return int(cursor.lastrowid)


def get_project(connection: sqlite3.Connection, project_id: int) -> dict[str, Any] | None:
    """Read one project by id.

    Parameters:
        connection: Active SQLite connection.
        project_id: Project id.

    Returns:
        A project dictionary or None if missing.

    Side effects:
        Executes a SELECT query.
    """
    row = connection.execute(
        "SELECT id, name, description, address, created_at FROM projects WHERE id = ?",
        (project_id,),
    ).fetchone()
    return _row_to_dict(row) if row else None


def get_project_with_file_count(connection: sqlite3.Connection, project_id: int) -> dict[str, Any] | None:
    """Read one project by id with aggregated linked file count."""
    row = connection.execute(
        """
        SELECT
            p.id,
            p.name,
            p.description,
            p.address,
            p.created_at,
            COUNT(f.id) AS file_count
        FROM projects p
        LEFT JOIN files f ON f.project_id = p.id
        WHERE p.id = ?
        GROUP BY p.id
        """,
        (project_id,),
    ).fetchone()
    return _row_to_dict(row) if row else None


def list_projects(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Read all projects.

    Parameters:
        connection: Active SQLite connection.

    Returns:
        A list of project dictionaries ordered by newest first.

    Side effects:
        Executes a SELECT query.
    """
    rows = connection.execute(
        """
        SELECT
            p.id,
            p.name,
            p.description,
            p.address,
            p.created_at,
            COUNT(f.id) AS file_count
        FROM projects p
        LEFT JOIN files f ON f.project_id = p.id
        GROUP BY p.id
        ORDER BY p.id DESC
        """
    ).fetchall()
    return [_row_to_dict(row) for row in rows]


def create_file(
    connection: sqlite3.Connection,
    project_id: int,
    filename: str,
    file_type: str,
    file_path: str,
    status: str = "pending",
) -> int:
    """Insert one project file metadata row.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        filename: Original file name.
        file_type: Canonical type label (e.g. pdf, ifc, csv).
        file_path: Saved filesystem path.
        status: Current pipeline status.

    Returns:
        The inserted file id.

    Side effects:
        Inserts into `files` and commits.
    """
    cursor = connection.execute(
        """
        INSERT INTO files (project_id, filename, file_type, file_path, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        (project_id, filename, file_type, file_path, status),
    )
    connection.commit()
    return int(cursor.lastrowid)


def list_files(connection: sqlite3.Connection, project_id: int) -> list[dict[str, Any]]:
    """Read file metadata for a project.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.

    Returns:
        A list of file dictionaries ordered by newest first.

    Side effects:
        Executes a SELECT query.
    """
    rows = connection.execute(
        """
        SELECT id, project_id, filename, file_type, file_path, status, created_at
        FROM files
        WHERE project_id = ?
        ORDER BY id DESC
        """,
        (project_id,),
    ).fetchall()
    return [_row_to_dict(row) for row in rows]


def create_chunk(
    connection: sqlite3.Connection,
    project_id: int,
    file_id: int | None,
    source_type: str,
    text: str,
    metadata: dict[str, Any] | None = None,
) -> int:
    """Insert one extracted chunk.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        file_id: Optional source file id.
        source_type: Source type tag.
        text: Chunk text payload.
        metadata: Optional structured metadata serialized as JSON.

    Returns:
        The inserted chunk id.

    Side effects:
        Inserts into `chunks` and commits.
    """
    payload = json.dumps(metadata or {}, ensure_ascii=False)
    cursor = connection.execute(
        """
        INSERT INTO chunks (project_id, file_id, source_type, text, metadata)
        VALUES (?, ?, ?, ?, ?)
        """,
        (project_id, file_id, source_type, text, payload),
    )
    connection.commit()
    return int(cursor.lastrowid)


def list_chunks(
    connection: sqlite3.Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read chunks for a project (optionally restricted to one file).

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        file_id: Optional file filter.

    Returns:
        A list of chunk dictionaries ordered by insertion, with metadata deserialized.

    Side effects:
        Executes one SELECT query.
    """
    if file_id is None:
        rows = connection.execute(
            """
            SELECT id, project_id, file_id, source_type, text, metadata, created_at
            FROM chunks
            WHERE project_id = ?
            ORDER BY id ASC
            """,
            (project_id,),
        ).fetchall()
    else:
        rows = connection.execute(
            """
            SELECT id, project_id, file_id, source_type, text, metadata, created_at
            FROM chunks
            WHERE project_id = ? AND file_id = ?
            ORDER BY id ASC
            """,
            (project_id, file_id),
        ).fetchall()

    parsed: list[dict[str, Any]] = []
    for row in rows:
        row_dict = _row_to_dict(row)
        row_dict["metadata"] = json.loads(row_dict["metadata"])
        parsed.append(row_dict)
    return parsed


def upsert_chunk_embedding(
    connection: sqlite3.Connection,
    chunk_id: int,
    embedding: Sequence[float],
) -> None:
    """Insert or replace one chunk embedding row.

    Parameters:
        connection: Active SQLite connection.
        chunk_id: Linked chunk id.
        embedding: Numeric embedding vector matching configured dimension.

    Returns:
        None.

    Side effects:
        Deletes prior vector for chunk_id, inserts new vector bytes, and commits.
    """
    vector = [float(value) for value in embedding]
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    if len(vector) != embedding_dim:
        msg = f"Embedding length must be {embedding_dim}, got {len(vector)}."
        raise ValueError(msg)

    connection.execute("DELETE FROM chunk_embeddings WHERE chunk_id = ?", (chunk_id,))
    connection.execute(
        "INSERT INTO chunk_embeddings (chunk_id, embedding) VALUES (?, ?)",
        (chunk_id, sqlite_vec.serialize_float32(vector)),
    )
    connection.commit()


def get_chunk_embedding(connection: sqlite3.Connection, chunk_id: int) -> bytes | None:
    """Read serialized embedding bytes for one chunk.

    Parameters:
        connection: Active SQLite connection.
        chunk_id: Linked chunk id.

    Returns:
        Serialized float32 bytes or None when missing.

    Side effects:
        Executes one SELECT query.
    """
    row = connection.execute(
        "SELECT embedding FROM chunk_embeddings WHERE chunk_id = ?",
        (chunk_id,),
    ).fetchone()
    return bytes(row["embedding"]) if row else None


def create_chat_message(
    connection: sqlite3.Connection,
    project_id: int,
    role: str,
    content: str,
    sources: list[dict[str, Any]] | None = None,
) -> int:
    """Insert one chat message.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        role: Message role (user/assistant/system).
        content: Message text content.
        sources: Optional citation/source payload serialized to JSON.

    Returns:
        The inserted chat message id.

    Side effects:
        Inserts into `chat_messages` and commits.
    """
    payload = json.dumps(sources or [], ensure_ascii=False)
    cursor = connection.execute(
        """
        INSERT INTO chat_messages (project_id, role, content, sources)
        VALUES (?, ?, ?, ?)
        """,
        (project_id, role, content, payload),
    )
    connection.commit()
    return int(cursor.lastrowid)


def list_chat_messages(connection: sqlite3.Connection, project_id: int) -> list[dict[str, Any]]:
    """Read chat messages for a project.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.

    Returns:
        A list of chat message dictionaries ordered oldest to newest, with sources deserialized.

    Side effects:
        Executes one SELECT query.
    """
    rows = connection.execute(
        """
        SELECT id, project_id, role, content, sources, created_at
        FROM chat_messages
        WHERE project_id = ?
        ORDER BY id ASC
        """,
        (project_id,),
    ).fetchall()

    parsed: list[dict[str, Any]] = []
    for row in rows:
        row_dict = _row_to_dict(row)
        row_dict["sources"] = json.loads(row_dict["sources"])
        parsed.append(row_dict)
    return parsed


def create_carbon_report(
    connection: sqlite3.Connection,
    project_id: int,
    file_id: int | None,
    material: str,
    volume_m3: float,
    carbon_kgco2e: float,
    factor_source: str,
) -> int:
    """Insert one carbon report line.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        file_id: Optional source file id.
        material: Material name/category.
        volume_m3: Volume in cubic meters.
        carbon_kgco2e: Embodied carbon estimate.
        factor_source: Name/version of emissions factor source.

    Returns:
        The inserted carbon report id.

    Side effects:
        Inserts into `carbon_reports` and commits.
    """
    cursor = connection.execute(
        """
        INSERT INTO carbon_reports (
            project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source),
    )
    connection.commit()
    return int(cursor.lastrowid)


def list_carbon_reports(
    connection: sqlite3.Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read carbon reports for a project (optionally filtered by file).

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        file_id: Optional file filter.

    Returns:
        A list of carbon report dictionaries ordered by insertion.

    Side effects:
        Executes one SELECT query.
    """
    if file_id is None:
        rows = connection.execute(
            """
            SELECT id, project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source
            FROM carbon_reports
            WHERE project_id = ?
            ORDER BY id ASC
            """,
            (project_id,),
        ).fetchall()
    else:
        rows = connection.execute(
            """
            SELECT id, project_id, file_id, material, volume_m3, carbon_kgco2e, factor_source
            FROM carbon_reports
            WHERE project_id = ? AND file_id = ?
            ORDER BY id ASC
            """,
            (project_id, file_id),
        ).fetchall()

    return [_row_to_dict(row) for row in rows]


def create_pipeline_run(
    connection: sqlite3.Connection,
    project_id: int,
    file_id: int | None,
    status: str,
    chunk_count: int = 0,
    error_msg: str | None = None,
    duration_ms: int | None = None,
) -> int:
    """Insert one pipeline run audit record.

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        file_id: Optional source file id.
        status: Run status label.
        chunk_count: Number of generated chunks.
        error_msg: Optional error details when failed.
        duration_ms: Optional runtime in milliseconds.

    Returns:
        The inserted pipeline run id.

    Side effects:
        Inserts into `pipeline_runs` and commits.
    """
    cursor = connection.execute(
        """
        INSERT INTO pipeline_runs (
            project_id, file_id, status, chunk_count, error_msg, duration_ms
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (project_id, file_id, status, chunk_count, error_msg, duration_ms),
    )
    connection.commit()
    return int(cursor.lastrowid)


def list_pipeline_runs(
    connection: sqlite3.Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read pipeline run history for a project (optionally filtered by file).

    Parameters:
        connection: Active SQLite connection.
        project_id: Parent project id.
        file_id: Optional file filter.

    Returns:
        A list of pipeline run dictionaries ordered newest first.

    Side effects:
        Executes one SELECT query.
    """
    if file_id is None:
        rows = connection.execute(
            """
            SELECT id, project_id, file_id, status, chunk_count, error_msg, duration_ms, run_at
            FROM pipeline_runs
            WHERE project_id = ?
            ORDER BY id DESC
            """,
            (project_id,),
        ).fetchall()
    else:
        rows = connection.execute(
            """
            SELECT id, project_id, file_id, status, chunk_count, error_msg, duration_ms, run_at
            FROM pipeline_runs
            WHERE project_id = ? AND file_id = ?
            ORDER BY id DESC
            """,
            (project_id, file_id),
        ).fetchall()

    return [_row_to_dict(row) for row in rows]
