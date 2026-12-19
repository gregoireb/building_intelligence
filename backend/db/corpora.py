"""Tenant-scoped licensed corpora (migration core/0014, ADR 0001 "Licensed corpora", #85).

A corpus (norms such as DTU, Eurocodes, DIN, label referentials) belongs to one tenant. Its
documents (`corpus_files`), chunks (`corpus_chunks`) and vectors (`corpus_chunk_embeddings`) are
linked to the corpus, never to a project. A project's assistant retrieves from a corpus only
when it is enabled for the project (`project_corpora`) and its licence has not expired.

Every helper reads or writes tenant-owned tables with forced row-level security: call them inside
`backend.db.tenancy.tenant_tx`. The corpus ids searched for a project are always computed here,
server-side, from `project_corpora`; they never come from the client or the model.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.database import Connection, _set_vector_search_settings, vector_literal

# `source_type` of corpus chunks in citations (`sources`) and in provenance bundles.
CORPUS_CHUNK_SOURCE_TYPE = "corpus_chunk"

_CORPUS_COLUMNS = """
    c.id, c.name, c.description, c.licence_name, c.licensor, c.licence_expires_at, c.licence_notes,
    c.created_by, c.created_at, c.updated_at,
    (c.licence_expires_at IS NULL OR c.licence_expires_at > now()) AS licence_active,
    (SELECT count(*) FROM corpus_files f WHERE f.tenant_id = c.tenant_id AND f.corpus_id = c.id) AS file_count,
    (SELECT count(*) FROM corpus_chunks k WHERE k.tenant_id = c.tenant_id AND k.corpus_id = c.id) AS chunk_count,
    (SELECT count(*) FROM project_corpora pc WHERE pc.tenant_id = c.tenant_id AND pc.corpus_id = c.id) AS project_count
"""
_UPDATABLE = ("name", "description", "licence_name", "licensor", "licence_expires_at", "licence_notes")


class DuplicateCorpusNameError(ValueError):
    """Another corpus of the tenant has the same name (case-insensitive)."""


# --------------------------------------------------------------------------- corpora


def create_corpus(conn: Connection, values: dict[str, Any]) -> int:
    """Insert one corpus of the current tenant; returns its id."""
    columns = [column for column in _UPDATABLE if column in values]
    placeholders = ", ".join(f"%({column})s" for column in columns)
    try:
        with conn.transaction():
            row = conn.execute(
                f"INSERT INTO corpora ({', '.join(columns)}) VALUES ({placeholders}) RETURNING id",  # noqa: S608
                {column: values[column] for column in columns},
            ).fetchone()
    except psycopg.errors.UniqueViolation as exc:
        raise DuplicateCorpusNameError(values.get("name")) from exc
    return int(row["id"])


def update_corpus(conn: Connection, corpus_id: int, changes: dict[str, Any]) -> bool:
    """Update licence metadata / name of one corpus; False when it does not exist."""
    columns = [column for column in _UPDATABLE if column in changes]
    if not columns:
        return get_corpus(conn, corpus_id) is not None
    assignments = ", ".join(f"{column} = %({column})s" for column in columns)
    params = {column: changes[column] for column in columns} | {"corpus_id": corpus_id}
    try:
        with conn.transaction():
            return bool(
                conn.execute(
                    f"UPDATE corpora SET {assignments}, updated_at = now() WHERE id = %(corpus_id)s",  # noqa: S608
                    params,
                ).rowcount
            )
    except psycopg.errors.UniqueViolation as exc:
        raise DuplicateCorpusNameError(changes.get("name")) from exc


def get_corpus(conn: Connection, corpus_id: int) -> dict[str, Any] | None:
    """One corpus of the current tenant with its counts, or None."""
    return conn.execute(
        f"SELECT {_CORPUS_COLUMNS} FROM corpora c WHERE c.id = %s",  # noqa: S608
        (corpus_id,),
    ).fetchone()


def list_corpora(conn: Connection) -> list[dict[str, Any]]:
    """Every corpus of the current tenant, by name."""
    return conn.execute(
        f"SELECT {_CORPUS_COLUMNS} FROM corpora c ORDER BY lower(c.name), c.id"  # noqa: S608
    ).fetchall()


def delete_corpus(conn: Connection, corpus_id: int) -> bool:
    """Delete one corpus; files, chunks, vectors and project enablements cascade."""
    return bool(conn.execute("DELETE FROM corpora WHERE id = %s", (corpus_id,)).rowcount)


# --------------------------------------------------------------------------- project enablement


def list_project_corpora(conn: Connection, project_id: int) -> list[dict[str, Any]]:
    """Every corpus of the tenant with `enabled` (for this project), `enabled_at`, `enabled_by`."""
    return conn.execute(
        f"""
        SELECT {_CORPUS_COLUMNS},
               (pc.corpus_id IS NOT NULL) AS enabled, pc.enabled_at, pc.enabled_by
        FROM corpora c
        LEFT JOIN project_corpora pc
               ON pc.tenant_id = c.tenant_id AND pc.corpus_id = c.id AND pc.project_id = %s
        ORDER BY lower(c.name), c.id
        """,  # noqa: S608
        (project_id,),
    ).fetchall()


def enable_corpus_for_project(conn: Connection, project_id: int, corpus_id: int) -> bool:
    """Enable a corpus for a project; True when it was not enabled yet."""
    return bool(
        conn.execute(
            "INSERT INTO project_corpora (project_id, corpus_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (project_id, corpus_id),
        ).rowcount
    )


def disable_corpus_for_project(conn: Connection, project_id: int, corpus_id: int) -> bool:
    """Disable a corpus for a project; True when it was enabled."""
    return bool(
        conn.execute(
            "DELETE FROM project_corpora WHERE project_id = %s AND corpus_id = %s", (project_id, corpus_id)
        ).rowcount
    )


def searchable_corpus_ids(conn: Connection, project_id: int) -> list[int]:
    """Corpora a project's assistant may retrieve from: enabled for it, licence not expired."""
    rows = conn.execute(
        """
        SELECT c.id
        FROM project_corpora pc
        JOIN corpora c ON c.tenant_id = pc.tenant_id AND c.id = pc.corpus_id
        WHERE pc.project_id = %s
          AND (c.licence_expires_at IS NULL OR c.licence_expires_at > now())
        ORDER BY c.id
        """,
        (project_id,),
    ).fetchall()
    return [int(row["id"]) for row in rows]


# --------------------------------------------------------------------------- files


def allocate_corpus_file_id(conn: Connection) -> int:
    """Reserve a corpus file id before the row is inserted (the id is part of the storage key)."""
    row = conn.execute("SELECT nextval(pg_get_serial_sequence('corpus_files', 'id')) AS id").fetchone()
    return int(row["id"])


def create_corpus_file(
    conn: Connection,
    *,
    file_id: int,
    corpus_id: int,
    filename: str,
    file_type: str,
    storage_key: str,
    sha256: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO corpus_files (id, corpus_id, filename, file_type, storage_key, sha256)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (file_id, corpus_id, filename, file_type, storage_key, sha256),
    )


_FILE_COLUMNS = (
    "id, corpus_id, filename, file_type, storage_key, sha256, status, chunk_count, error_msg, "
    "uploaded_by, created_at, processed_at"
)


def get_corpus_file(conn: Connection, corpus_id: int, file_id: int) -> dict[str, Any] | None:
    return conn.execute(
        f"SELECT {_FILE_COLUMNS} FROM corpus_files WHERE corpus_id = %s AND id = %s",  # noqa: S608
        (corpus_id, file_id),
    ).fetchone()


def list_corpus_files(conn: Connection, corpus_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        f"SELECT {_FILE_COLUMNS} FROM corpus_files WHERE corpus_id = %s ORDER BY id DESC",  # noqa: S608
        (corpus_id,),
    ).fetchall()


def list_corpus_storage_keys(conn: Connection, corpus_id: int) -> list[str]:
    rows = conn.execute("SELECT storage_key FROM corpus_files WHERE corpus_id = %s", (corpus_id,)).fetchall()
    return [str(row["storage_key"]) for row in rows]


def delete_corpus_file(conn: Connection, corpus_id: int, file_id: int) -> bool:
    return bool(
        conn.execute("DELETE FROM corpus_files WHERE corpus_id = %s AND id = %s", (corpus_id, file_id)).rowcount
    )


def set_corpus_file_status(
    conn: Connection,
    file_id: int,
    status: str,
    *,
    chunk_count: int | None = None,
    error_msg: str | None = None,
) -> None:
    """Record the ingestion state of a corpus file (`processed_at` set on a final state)."""
    conn.execute(
        """
        UPDATE corpus_files
        SET status = %(status)s,
            chunk_count = COALESCE(%(chunk_count)s, chunk_count),
            error_msg = %(error_msg)s,
            processed_at = CASE WHEN %(status)s IN ('success', 'partial', 'failed') THEN now() END
        WHERE id = %(file_id)s
        """,
        {"status": status, "chunk_count": chunk_count, "error_msg": error_msg, "file_id": file_id},
    )


# --------------------------------------------------------------------------- chunks and vectors


def create_corpus_chunk(
    conn: Connection,
    corpus_id: int,
    file_id: int,
    source_type: str,
    text: str,
    metadata: dict[str, Any] | None = None,
) -> int:
    """Insert one corpus chunk; its id comes from the `chunks` sequence (unique across both)."""
    row = conn.execute(
        """
        INSERT INTO corpus_chunks (corpus_id, file_id, source_type, text, metadata)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (corpus_id, file_id, source_type, text, Jsonb(metadata or {})),
    ).fetchone()
    return int(row["id"])


def upsert_corpus_chunk_embedding(conn: Connection, chunk_id: int, embedding: Sequence[float]) -> None:
    """Insert or replace the vector of one corpus chunk (tenant / corpus copied from the chunk)."""
    vector = [float(value) for value in embedding]
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    if len(vector) != embedding_dim:
        msg = f"Embedding length must be {embedding_dim}, got {len(vector)}."
        raise ValueError(msg)
    inserted = conn.execute(
        """
        INSERT INTO corpus_chunk_embeddings (chunk_id, tenant_id, corpus_id, embedding)
        SELECT k.id, k.tenant_id, k.corpus_id, %s::vector
        FROM corpus_chunks k
        WHERE k.id = %s
        ON CONFLICT (chunk_id) DO UPDATE SET embedding = EXCLUDED.embedding
        """,
        (vector_literal(vector), chunk_id),
    ).rowcount
    if inserted != 1:
        msg = f"Corpus chunk {chunk_id} not found."
        raise ValueError(msg)


def search_similar_corpus_chunks(
    conn: Connection,
    corpus_ids: Sequence[int],
    query_embedding: Sequence[float],
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Corpus chunks closest to a query vector, restricted to `corpus_ids` (cosine, ascending).

    Same shape as `search_similar_chunks` plus the corpus and licence of each chunk. Must run
    inside `tenant_tx` (RLS, transaction-local pgvector settings). `corpus_ids` must come from
    `searchable_corpus_ids`.
    """
    if not corpus_ids:
        return []
    if conn.info.transaction_status == TransactionStatus.IDLE:
        msg = "search_similar_corpus_chunks must run inside a transaction (backend.db.tenancy.tenant_tx)."
        raise RuntimeError(msg)
    _set_vector_search_settings(conn)
    return conn.execute(
        """
        WITH candidates AS MATERIALIZED (
            SELECT e.chunk_id, e.embedding <=> %(query)s::vector AS distance
            FROM corpus_chunk_embeddings e
            WHERE e.corpus_id = ANY(%(corpus_ids)s)
            ORDER BY e.embedding <=> %(query)s::vector
            LIMIT %(limit)s
        )
        SELECT k.id, k.corpus_id, k.file_id, k.source_type AS document_type, k.text, k.metadata,
               cand.distance, c.name AS corpus_name, c.licence_name, c.licensor, c.licence_expires_at,
               f.filename
        FROM candidates cand
        JOIN corpus_chunks k ON k.id = cand.chunk_id
        JOIN corpora c ON c.tenant_id = k.tenant_id AND c.id = k.corpus_id
        JOIN corpus_files f ON f.tenant_id = k.tenant_id AND f.corpus_id = k.corpus_id AND f.id = k.file_id
        ORDER BY cand.distance ASC, k.id ASC
        """,
        {"query": vector_literal(query_embedding), "corpus_ids": list(corpus_ids), "limit": int(limit)},
    ).fetchall()


def latest_corpus_chunks(conn: Connection, corpus_ids: Sequence[int], limit: int) -> list[dict[str, Any]]:
    """Fallback when vector search fails: the most recent chunks of `corpus_ids`."""
    if not corpus_ids:
        return []
    return conn.execute(
        """
        SELECT k.id, k.corpus_id, k.file_id, k.source_type AS document_type, k.text, k.metadata,
               c.name AS corpus_name, c.licence_name, c.licensor, c.licence_expires_at, f.filename
        FROM corpus_chunks k
        JOIN corpora c ON c.tenant_id = k.tenant_id AND c.id = k.corpus_id
        JOIN corpus_files f ON f.tenant_id = k.tenant_id AND f.corpus_id = k.corpus_id AND f.id = k.file_id
        WHERE k.corpus_id = ANY(%s)
        ORDER BY k.id DESC
        LIMIT %s
        """,
        (list(corpus_ids), int(limit)),
    ).fetchall()


def get_corpus_chunks_with_files(conn: Connection, chunk_ids: Sequence[int]) -> list[dict[str, Any]]:
    """Corpus chunks by id with their file and corpus (provenance bundles of cited answers)."""
    if not chunk_ids:
        return []
    return conn.execute(
        """
        SELECT k.id, k.file_id, k.source_type, k.text, k.metadata, k.created_at, k.corpus_id,
               f.filename, f.file_type, f.storage_key, NULL::text AS file_path, f.sha256 AS file_sha256,
               f.created_at AS file_created_at,
               c.name AS corpus_name, c.licence_name, c.licensor, c.licence_expires_at
        FROM corpus_chunks k
        JOIN corpus_files f ON f.tenant_id = k.tenant_id AND f.corpus_id = k.corpus_id AND f.id = k.file_id
        JOIN corpora c ON c.tenant_id = k.tenant_id AND c.id = k.corpus_id
        WHERE k.id = ANY(%s)
        ORDER BY k.id
        """,
        (list(chunk_ids),),
    ).fetchall()


def corpus_citation(row: dict[str, Any]) -> dict[str, Any]:
    """How a retrieved corpus chunk is cited: corpus name and licence (never the licence notes)."""
    expires = row.get("licence_expires_at")
    return {
        "corpus_id": int(row["corpus_id"]),
        "corpus_name": str(row["corpus_name"]),
        "licence_name": str(row["licence_name"]),
        "licensor": row.get("licensor"),
        "licence_expires_at": expires.isoformat() if hasattr(expires, "isoformat") else expires,
        "document": row.get("filename"),
    }


def citation_label(citation: dict[str, Any]) -> str:
    """Human-readable source label, e.g. `Eurocodes (licensed corpus; licence: AFNOR subscription, AFNOR)`."""
    licence = citation["licence_name"]
    if citation.get("licensor"):
        licence = f"{licence}, {citation['licensor']}"
    return f"{citation['corpus_name']} (licensed corpus; licence: {licence})"
