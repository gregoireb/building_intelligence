"""Shared helpers for agent tools (used by module tool factories and the grounded fallback)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from pydantic import BaseModel, ConfigDict, Field

from backend.core.config import settings
from backend.db.database import Connection, search_similar_chunks
from backend.db.tenancy import TenantContext, tenant_tx

logger = logging.getLogger(__name__)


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


def search_project_chunks(
    conn: Connection,
    project_id: int,
    query_embedding: list[float],
    limit: int = 8,
) -> tuple[list[dict[str, Any]], bool]:
    """Vector search inside the current tenant transaction, falling back to the latest chunks.

    Returns the rows and whether they carry distances. The search runs in a savepoint so a
    pgvector failure leaves the surrounding transaction usable for the fallback.
    """
    try:
        with conn.transaction():
            return search_similar_chunks(conn, project_id, query_embedding, limit=limit), True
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
        return rows, False
