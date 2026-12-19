"""Shared helpers for agent tools (used by module tool factories and the grounded fallback)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from pydantic import BaseModel, ConfigDict, Field

from backend.core.config import settings
from backend.db.corpora import (
    corpus_citation,
    latest_corpus_chunks,
    search_similar_corpus_chunks,
    searchable_corpus_ids,
)
from backend.db.database import Connection, search_similar_chunks
from backend.db.modules import enabled_module_keys
from backend.db.tenancy import TenantContext, tenant_tx

logger = logging.getLogger(__name__)

# Key of the licensed-corpora module (backend/modules/corpora); not imported to avoid a cycle.
CORPORA_MODULE_KEY = "corpora"


# Only argument the model may pass to an agent tool. The project scope is deliberately absent: it
# is bound server-side when the tools are built for a request, so text in a prompt or in an uploaded
# document cannot redirect a tool to another project. Unknown arguments are rejected. (Comment, not
# docstring: a docstring would be sent to the model as the schema description.)
class ToolQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(description="The user's question or the information to look up.")


@contextmanager
def read_only_tool_tx(conn: Connection, tenant: TenantContext) -> Iterator[None]:
    """Run tool queries in a read-only tenant transaction with a per-statement timeout."""
    with tenant_tx(
        conn,
        tenant,
        read_only=True,
        statement_timeout_ms=int(settings.AGENT_TOOL_STATEMENT_TIMEOUT_MS),
    ):
        yield


def corpora_enabled_for_tenant(conn: Connection) -> bool:
    """Whether the `corpora` module is enabled for the transaction's tenant."""
    return CORPORA_MODULE_KEY in enabled_module_keys(conn)


def search_project_chunks(
    conn: Connection,
    project_id: int,
    query_embedding: list[float],
    limit: int = 8,
    *,
    include_corpora: bool | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Vector search inside the current tenant transaction, falling back to the latest chunks.

    Searches the project's chunks and, when the `corpora` module is enabled (`include_corpora`;
    None reads the tenant's modules), the chunks of the licensed corpora enabled for the project
    whose licence has not expired. The corpus ids are derived here from `project_corpora`, inside
    the tenant transaction (RLS), never from the model. Both result sets are merged by distance
    and cut to `limit`; corpus rows carry a `corpus` citation (name, licence).

    Returns the rows and whether they carry distances. The search runs in a savepoint so a
    pgvector failure leaves the surrounding transaction usable for the fallback.
    """
    if include_corpora is None:
        include_corpora = corpora_enabled_for_tenant(conn)
    corpus_ids = searchable_corpus_ids(conn, project_id) if include_corpora else []
    try:
        with conn.transaction():
            rows = [dict(row) for row in search_similar_chunks(conn, project_id, query_embedding, limit=limit)]
            corpus_rows = search_similar_corpus_chunks(conn, corpus_ids, query_embedding, limit=limit)
        rows.extend(_with_citation(row) for row in corpus_rows)
        rows.sort(key=lambda row: (float(row["distance"]), int(row["id"])))
        return rows[: int(limit)], True
    except psycopg.Error:
        logger.warning("Vector search failed; falling back to most recent chunks.", exc_info=True)
        rows = conn.execute(
            """
            SELECT id, text, metadata
            FROM chunks
            WHERE project_id = %s
            ORDER BY id DESC
            LIMIT %s
            """,
            (project_id, int(limit)),
        ).fetchall()
        rows = [dict(row) for row in rows]
        rows.extend(_with_citation(row) for row in latest_corpus_chunks(conn, corpus_ids, limit))
        return rows[: int(limit)], False


def _with_citation(row: dict[str, Any]) -> dict[str, Any]:
    """A corpus chunk row as returned to tools: text, metadata, distance and its `corpus` citation."""
    return {
        "id": row["id"],
        "text": row["text"],
        "metadata": row["metadata"],
        "distance": row.get("distance"),
        "corpus": corpus_citation(row),
    }
