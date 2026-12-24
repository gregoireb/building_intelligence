"""PostgreSQL database layer with pgvector integration for vector retrieval."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Sequence
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from backend.core.config import settings
from backend.core.embedding_constants import embedding_dimension_for_model
from backend.db.keyset import keyset_condition, limit_clause

Connection = psycopg.Connection

# Tenant-owned tables: `tenant_id` column, row-level security forced (migrations 0003, 0004,
# 0006 for the RBAC memberships, 0007 for the audit log, 0008 for local-account invitations,
# 0012 for module enablement, 0014 for licensed corpora, 0018 for the emission-factor library).
TENANT_TABLE_NAMES: tuple[str, ...] = (
    "projects",
    "files",
    "chunks",
    "chunk_embeddings",
    "chat_messages",
    "carbon_reports",
    "pipeline_runs",
    "tenant_memberships",
    "project_memberships",
    "tenant_role_mappings",
    "audit_events",
    "tenant_invitations",
    "tenant_modules",
    "tenant_audit_settings",
    "tenant_security_policies",
    "corpora",
    "project_corpora",
    "corpus_files",
    "corpus_chunks",
    "corpus_chunk_embeddings",
    "emission_factor_datasets",
    "emission_factors",
)
# Tenant tables the runtime role may only INSERT into and SELECT from (migration 0007).
APPEND_ONLY_TABLE_NAMES: tuple[str, ...] = ("audit_events",)
# Shared tables the runtime role may only read: the tenant registry, managed by the owner role
# (`python -m backend.tenants`). Since migration 0015 RLS shows the runtime role only the row of
# the transaction's tenant; lookups before the tenant is known use the `tenant_lookup_*` functions.
READ_ONLY_TABLE_NAMES: tuple[str, ...] = ("tenants",)
# Shared tables on which the runtime role has no privilege at all: the credential tables of local
# accounts (migrations 0008, 0009 and 0017: MFA, email retry queue, passkeys; reached through the `local_auth_*` SECURITY DEFINER
# functions), the identity mappings of the registry (`tenant_lookup_*` functions) and the
# break-glass log of `bi_ops` (migration 0015).
PRIVATE_TABLE_NAMES: tuple[str, ...] = (
    "local_credentials",
    "refresh_token_families",
    "refresh_tokens",
    "password_reset_tokens",
    "local_mfa_totp",
    "local_mfa_recovery_codes",
    "local_mfa_challenges",
    "local_email_outbox",
    "local_webauthn_credentials",
    "tenant_identities",
    "ops_access_log",
)
# Tenant tables carrying `project_id` with the RESTRICTIVE `project_access` policy (migration
# 0015): rows of a project are visible only to its members, tenant-wide roles and declared jobs.
PROJECT_SCOPED_TABLE_NAMES: tuple[str, ...] = (
    "projects",
    "files",
    "chunks",
    "chunk_embeddings",
    "chat_messages",
    "carbon_reports",
    "pipeline_runs",
    "project_corpora",
)
SHARED_TABLE_NAMES: tuple[str, ...] = (*READ_ONLY_TABLE_NAMES, "users", "user_identities", *PRIVATE_TABLE_NAMES)
TABLE_NAMES: tuple[str, ...] = (*TENANT_TABLE_NAMES, *SHARED_TABLE_NAMES)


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


def check_embedding_dimension(conn: Connection) -> None:
    """Fail when the stored vector dimension does not match the configured embedding model.

    Raises:
        RuntimeError: the `chunk_embeddings` table must be rebuilt after a model change.
    """
    embedding_dim = embedding_dimension_for_model(settings.EMBEDDING_MODEL)
    stored_dim = _existing_embedding_dimension(conn)
    if stored_dim is not None and stored_dim != embedding_dim:
        msg = (
            f"chunk_embeddings stores {stored_dim}-dim vectors but EMBEDDING_MODEL "
            f"'{settings.EMBEDDING_MODEL}' produces {embedding_dim}. Drop the "
            "chunk_embeddings table and re-embed project chunks after changing models."
        )
        raise RuntimeError(msg)


def _insert_returning_id(connection: Connection, query: str, params: Sequence[Any]) -> int:
    row = connection.execute(query + " RETURNING id", params).fetchone()
    if row is None:  # pragma: no cover - INSERT ... RETURNING always yields a row
        msg = "Insert did not return an id."
        raise RuntimeError(msg)
    return int(row["id"])


# Every helper below reads or writes tenant-owned tables. Call them inside
# `backend.db.tenancy.tenant_tx`: row-level security then scopes them to the transaction's
# tenant, and inserts take `tenant_id` (and the author columns) from it by default.


def create_project(
    connection: Connection,
    name: str,
    description: str | None = None,
    address: str | None = None,
) -> int:
    """Insert one project and return its id.

    The id is reserved first and the row inserted without `RETURNING`: with project-membership
    RLS (migration 0015) the creator may not see the row until they are added as its member.
    """
    project_id = int(
        connection.execute("SELECT nextval(pg_get_serial_sequence('projects', 'id')) AS id").fetchone()["id"]
    )
    connection.execute(
        "INSERT INTO projects (id, name, description, address) VALUES (%s, %s, %s, %s)",
        (project_id, name, description, address),
    )
    return project_id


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
        LEFT JOIN files f ON f.tenant_id = p.tenant_id AND f.project_id = p.id
        WHERE p.id = %s
        GROUP BY p.id
        """,
        (project_id,),
    ).fetchone()


def list_projects(
    connection: Connection,
    member_id: UUID | None = None,
    *,
    limit: int | None = None,
    after: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """Read the tenant's projects with file counts, newest first (`created_at`, `id`).

    `member_id`: only projects where that user holds a project role (RBAC visibility).
    `limit` / `after`: keyset page, rows after the `(created_at, id)` key `after`.
    """
    conditions, params = [], []
    if member_id is not None:
        conditions.append(
            "EXISTS (SELECT 1 FROM project_memberships pm "
            "WHERE pm.tenant_id = p.tenant_id AND pm.project_id = p.id AND pm.user_id = %s)"
        )
        params.append(member_id)
    keyset, keyset_params = keyset_condition(("p.created_at", "p.id"), after, descending=True)
    conditions.append(keyset)
    limit_sql, limit_params = limit_clause(limit)
    return connection.execute(
        f"""
        SELECT p.id, p.name, p.description, p.address, p.created_at, COUNT(f.id) AS file_count
        FROM projects p
        LEFT JOIN files f ON f.tenant_id = p.tenant_id AND f.project_id = p.id
        WHERE {" AND ".join(conditions)}
        GROUP BY p.id
        ORDER BY p.created_at DESC, p.id DESC
        {limit_sql}
        """,
        [*params, *keyset_params, *limit_params],
    ).fetchall()


def update_project(
    connection: Connection, project_id: int, changes: dict[str, str | None]
) -> bool:
    """Update name/description/address of one project; False when it does not exist."""
    allowed = {"name", "description", "address"}
    columns = [column for column in changes if column in allowed]
    if not columns:
        return get_project(connection, project_id) is not None
    assignments = ", ".join(f"{column} = %({column})s" for column in columns)
    params = {column: changes[column] for column in columns} | {"project_id": project_id}
    return bool(connection.execute(f"UPDATE projects SET {assignments} WHERE id = %(project_id)s", params).rowcount)


def allocate_file_id(connection: Connection) -> int:
    """Reserve a file id before the row is inserted (the id is part of the storage key)."""
    row = connection.execute("SELECT nextval(pg_get_serial_sequence('files', 'id')) AS id").fetchone()
    return int(row["id"])


def create_file(
    connection: Connection,
    project_id: int,
    filename: str,
    file_type: str,
    file_path: str | None = None,
    status: str = "pending",
    *,
    storage_key: str | None = None,
    file_id: int | None = None,
    sha256: str | None = None,
) -> int:
    """Insert one project file metadata row and return its id.

    Stored uploads have a `storage_key` (relative to STORAGE_ROOT, see `backend.core.storage`);
    `file_path` is only for files living outside the storage root (legacy rows, eval corpus).
    `file_id` comes from `allocate_file_id` when the id is needed before the insert.
    `sha256` is the hex SHA-256 of the stored bytes (provenance bundles).
    """
    if file_id is None:
        return _insert_returning_id(
            connection,
            """
            INSERT INTO files (project_id, filename, file_type, file_path, storage_key, status, sha256)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (project_id, filename, file_type, file_path, storage_key, status, sha256),
        )
    return _insert_returning_id(
        connection,
        """
        INSERT INTO files (id, project_id, filename, file_type, file_path, storage_key, status, sha256)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (file_id, project_id, filename, file_type, file_path, storage_key, status, sha256),
    )


def get_file(connection: Connection, project_id: int, file_id: int) -> dict[str, Any] | None:
    """Read one file of a project, or None when missing."""
    return connection.execute(
        """
        SELECT id, project_id, filename, file_type, file_path, storage_key, status, created_at, uploaded_by
        FROM files
        WHERE id = %s AND project_id = %s
        """,
        (file_id, project_id),
    ).fetchone()


def list_files(
    connection: Connection,
    project_id: int,
    *,
    limit: int | None = None,
    after: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """Read file metadata for a project, newest first (`created_at`, `id`; keyset page)."""
    keyset, keyset_params = keyset_condition(("created_at", "id"), after, descending=True)
    limit_sql, limit_params = limit_clause(limit)
    return connection.execute(
        f"""
        SELECT id, project_id, filename, file_type, file_path, storage_key, status, created_at, uploaded_by
        FROM files
        WHERE project_id = %s AND {keyset}
        ORDER BY created_at DESC, id DESC
        {limit_sql}
        """,
        [project_id, *keyset_params, *limit_params],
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

    # tenant_id / project_id are denormalized from the chunk (visible to this tenant only).
    inserted = connection.execute(
        """
        INSERT INTO chunk_embeddings (chunk_id, tenant_id, project_id, embedding)
        SELECT c.id, c.tenant_id, c.project_id, %s::vector
        FROM chunks c
        WHERE c.id = %s
        ON CONFLICT (chunk_id) DO UPDATE SET embedding = EXCLUDED.embedding
        """,
        (vector_literal(vector), chunk_id),
    ).rowcount
    if inserted != 1:
        msg = f"Chunk {chunk_id} not found."
        raise ValueError(msg)


def get_chunk_embedding(connection: Connection, chunk_id: int) -> list[float] | None:
    """Read the embedding vector of one chunk, or None when missing."""
    row = connection.execute(
        "SELECT embedding::text AS embedding FROM chunk_embeddings WHERE chunk_id = %s",
        (chunk_id,),
    ).fetchone()
    return [float(value) for value in json.loads(row["embedding"])] if row else None


def _set_vector_search_settings(connection: Connection) -> None:
    """Transaction-local pgvector settings that keep ANN recall under RLS filtering.

    With a global HNSW index, RLS and the project filter are applied *after* the index scan.
    Without iterative scans the scan stops after `hnsw.ef_search` candidates, so a small tenant
    silently gets fewer than `k` rows (ADR 0001 spike: 0 of 10). Iterative scans (pgvector >= 0.8)
    keep scanning until LIMIT is satisfied, bounded by `hnsw.max_scan_tuples`.
    """
    connection.execute(
        """
        SELECT set_config('hnsw.iterative_scan', %s, true),
               set_config('hnsw.ef_search', %s, true),
               set_config('hnsw.max_scan_tuples', %s, true)
        """,
        (
            settings.VECTOR_HNSW_ITERATIVE_SCAN,
            str(int(settings.VECTOR_HNSW_EF_SEARCH)),
            str(int(settings.VECTOR_HNSW_MAX_SCAN_TUPLES)),
        ),
    )


def search_similar_chunks(
    connection: Connection,
    project_id: int,
    query_embedding: Sequence[float],
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return the project chunks closest to a query vector (cosine distance, ascending).

    Must run inside a transaction (`tenant_tx`): the pgvector settings are transaction-local.
    Candidates are taken from `chunk_embeddings` alone (tenant_id / project_id are denormalized
    there, so RLS and the project filter need no join), materialized, then joined to `chunks`
    and re-sorted, because `relaxed_order` iterative scans may return them slightly out of order.
    For a selective filter (a project, a small tenant) the planner usually prefers the
    (tenant_id, project_id) B-tree and an exact sort; large tenants go through HNSW.
    """
    if connection.info.transaction_status == TransactionStatus.IDLE:
        msg = "search_similar_chunks must run inside a transaction (backend.db.tenancy.tenant_tx)."
        raise RuntimeError(msg)
    _set_vector_search_settings(connection)
    return connection.execute(
        """
        WITH candidates AS MATERIALIZED (
            SELECT e.chunk_id, e.embedding <=> %(query)s::vector AS distance
            FROM chunk_embeddings e
            WHERE e.project_id = %(project_id)s
            ORDER BY e.embedding <=> %(query)s::vector
            LIMIT %(limit)s
        )
        SELECT c.id, c.project_id, c.text, c.metadata, cand.distance
        FROM candidates cand
        JOIN chunks c ON c.id = cand.chunk_id
        ORDER BY cand.distance ASC, c.id ASC
        """,
        {"query": vector_literal(query_embedding), "project_id": project_id, "limit": int(limit)},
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


_ALL_USERS: Any = object()


def list_chat_messages(
    connection: Connection,
    project_id: int,
    user_id: UUID | None | Any = _ALL_USERS,
    *,
    limit: int | None = None,
    before: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """Read chat messages for a project, oldest to newest.

    `user_id`: only that user's thread (per-user threads, ADR 0002). Omitted: every thread,
    including messages without an author (stored before per-user threads).
    `limit`: the latest `limit` messages only (still returned oldest first); `before`: messages
    older than the `(created_at, id)` key `before` (keyset paging towards the start).
    """
    conditions, params = ["project_id = %s"], [project_id]
    if user_id is not _ALL_USERS:
        conditions.append("user_id IS NOT DISTINCT FROM %s")
        params.append(user_id)
    keyset, keyset_params = keyset_condition(("created_at", "id"), before, descending=True)
    conditions.append(keyset)
    if limit is None:
        return connection.execute(
            f"""
            SELECT id, project_id, user_id, role, content, sources, provenance, created_at
            FROM chat_messages
            WHERE {" AND ".join(conditions)}
            ORDER BY created_at ASC, id ASC
            """,
            [*params, *keyset_params],
        ).fetchall()
    rows = connection.execute(
        f"""
        SELECT id, project_id, user_id, role, content, sources, provenance, created_at
        FROM chat_messages
        WHERE {" AND ".join(conditions)}
        ORDER BY created_at DESC, id DESC
        LIMIT %s
        """,
        [*params, *keyset_params, max(0, int(limit))],
    ).fetchall()
    return rows[::-1]


def get_chat_message(connection: Connection, project_id: int, message_id: int) -> dict[str, Any] | None:
    """Read one chat message of a project, or None when missing."""
    return connection.execute(
        """
        SELECT id, project_id, user_id, role, content, sources, provenance, created_at
        FROM chat_messages
        WHERE project_id = %s AND id = %s
        """,
        (project_id, message_id),
    ).fetchone()


def get_question_for_answer(connection: Connection, answer: dict[str, Any]) -> dict[str, Any] | None:
    """The user message an assistant reply answers: the latest earlier user message of its thread."""
    return connection.execute(
        """
        SELECT id, project_id, user_id, role, content, created_at
        FROM chat_messages
        WHERE project_id = %s AND id < %s AND role = 'user' AND user_id IS NOT DISTINCT FROM %s
        ORDER BY id DESC
        LIMIT 1
        """,
        (answer["project_id"], answer["id"], answer.get("user_id")),
    ).fetchone()


def get_chunks_with_files(connection: Connection, project_id: int, chunk_ids: list[int]) -> list[dict[str, Any]]:
    """Chunks of a project by id, with the metadata and content hash of their source file."""
    if not chunk_ids:
        return []
    return connection.execute(
        """
        SELECT c.id, c.file_id, c.source_type, c.text, c.metadata, c.created_at,
               f.filename, f.file_type, f.storage_key, f.file_path, f.sha256 AS file_sha256,
               f.created_at AS file_created_at
        FROM chunks c
        LEFT JOIN files f ON f.id = c.file_id
        WHERE c.project_id = %s AND c.id = ANY(%s)
        ORDER BY c.id
        """,
        (project_id, list(chunk_ids)),
    ).fetchall()


# Columns of a carbon report row: quantities extracted from the model, then the calculation
# result and its provenance (migration 0018). `backend.modules.carbon.calculation` fills the
# result; a row without a usable emission factor keeps `carbon_kgco2e` NULL and says why.
CARBON_REPORT_COLUMNS = (
    "id, project_id, file_id, element_guid, ifc_type, material, volume_m3, area_m2, length_m, mass_kg, "
    "density_kg_m3, status, carbon_kgco2e, factor_source, factor_id, dataset_id, dataset_name, "
    "dataset_version, licence_name, data_quality_tier, lifecycle_modules, declared_unit, "
    "factor_kgco2e_per_unit, quantity_declared, unit_conversion, module_d_kgco2e, calculation_note, calculated_at"
)


def create_carbon_report(
    connection: Connection,
    project_id: int,
    file_id: int | None,
    material: str,
    volume_m3: float | None = None,
    *,
    element_guid: str | None = None,
    ifc_type: str | None = None,
    area_m2: float | None = None,
    length_m: float | None = None,
    mass_kg: float | None = None,
    density_kg_m3: float | None = None,
) -> int:
    """Insert the quantities of one element (status `pending`, no carbon yet) and return its id."""
    return _insert_returning_id(
        connection,
        """
        INSERT INTO carbon_reports (
            project_id, file_id, material, volume_m3, element_guid, ifc_type, area_m2, length_m,
            mass_kg, density_kg_m3
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (project_id, file_id, material, volume_m3, element_guid, ifc_type, area_m2, length_m, mass_kg, density_kg_m3),
    )


def list_carbon_reports(
    connection: Connection,
    project_id: int,
    file_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read carbon reports for a project (optionally filtered by file), in insertion order."""
    query = f"""
        SELECT {CARBON_REPORT_COLUMNS}
        FROM carbon_reports
        WHERE project_id = %s
    """  # noqa: S608 - constant column list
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
