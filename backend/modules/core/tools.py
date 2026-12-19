"""Core agent tools: semantic search over project chunks and structured project metrics."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.tools import BaseTool, tool

from backend.core.config import settings
from backend.db.corpora import CORPUS_CHUNK_SOURCE_TYPE, citation_label
from backend.db.database import json_value
from backend.modules.base import ToolContext
from backend.rag.embedder import embed_text
from backend.rag.tooling import CORPORA_MODULE_KEY, ToolQuery, read_only_tool_tx, search_project_chunks

_SQL_METRICS_QUERY = """
    WITH m AS (
        SELECT source_type, metadata
        FROM chunks
        WHERE project_id = %(project_id)s
    )
    SELECT
        COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'floor_area_m2') = 'number'
                          THEN (metadata->>'floor_area_m2')::float8 END), 0)
      + COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'area_m2') = 'number'
                          THEN (metadata->>'area_m2')::float8 END), 0)
      + COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'surface_m2') = 'number'
                          THEN (metadata->>'surface_m2')::float8 END), 0) AS total_floor_area_m2,
        COALESCE(SUM(CASE WHEN jsonb_typeof(metadata->'volume_m3') = 'number'
                          THEN (metadata->>'volume_m3')::float8 END), 0) AS total_volume_m3,
        SUM(CASE WHEN source_type = 'api' AND jsonb_typeof(metadata->'surface_m2') = 'number'
                 THEN (metadata->>'surface_m2')::float8 END) AS geoportail_surface_m2,
        MIN(CASE WHEN jsonb_typeof(metadata->'year_built') = 'number'
                      AND metadata->>'year_built' ~ '^-?[0-9]+$'
                 THEN (metadata->>'year_built')::int END) AS year_built_min,
        MAX(CASE WHEN jsonb_typeof(metadata->'year_built') = 'number'
                      AND metadata->>'year_built' ~ '^-?[0-9]+$'
                 THEN (metadata->>'year_built')::int END) AS year_built_max,
        (SELECT address FROM projects WHERE id = %(project_id)s) AS project_address
    FROM m
"""


def vector_search_tool(ctx: ToolContext) -> BaseTool:
    conn, tenant, project_id = ctx.conn, ctx.tenant, ctx.project_id
    include_corpora = None if ctx.modules is None else CORPORA_MODULE_KEY in ctx.modules

    @tool("vector_search", args_schema=ToolQuery)
    def vector_search(query: str) -> str:
        """Retrieve semantically similar chunks (pgvector) for narrative questions. Results with a
        `corpus` field come from a licensed norms corpus: cite its corpus name and licence."""
        query_embedding = embed_text(query)  # before the transaction: no DB work while encoding
        with read_only_tool_tx(conn, tenant):
            result, distances_available = search_project_chunks(
                conn,
                project_id,
                query_embedding,
                limit=int(settings.AGENT_RETRIEVAL_TOP_K),
                include_corpora=include_corpora,
            )
        rows = []
        sources = []
        for row in result:
            item: dict[str, Any] = {
                "id": int(row["id"]),
                "text": str(row["text"]),
                "metadata": json_value(row["metadata"], {}),
                "distance": float(row["distance"]) if distances_available else None,
            }
            corpus = row.get("corpus")
            if corpus:
                item["corpus"] = {**corpus, "cite_as": citation_label(corpus)}
                sources.append({"type": CORPUS_CHUNK_SOURCE_TYPE, "id": item["id"], "corpus": corpus})
            else:
                sources.append({"type": "chunk", "id": item["id"]})
            rows.append(item)
        response_payload = {"results": rows, "sources": sources}
        return json.dumps(response_payload, ensure_ascii=False)

    return vector_search


def sql_query_tool(ctx: ToolContext) -> BaseTool:
    conn, tenant, project_id = ctx.conn, ctx.tenant, ctx.project_id

    @tool("sql_query", args_schema=ToolQuery)
    def sql_query(query: str) -> str:
        """Compute structured project metrics (floor area, volume, construction years, address,
        cadastral surface) from the current project's data. The query text is not executed."""
        with read_only_tool_tx(conn, tenant):
            row = conn.execute(_SQL_METRICS_QUERY, {"project_id": project_id}).fetchone()
        row = row or {}

        def _number(value: Any) -> float | None:
            return float(value) if value is not None else None

        geo_surface = _number(row.get("geoportail_surface_m2"))
        response_payload = {
            "query": query,
            "metrics": {
                "total_floor_area_m2": _number(row.get("total_floor_area_m2")) or 0.0,
                "total_volume_m3": _number(row.get("total_volume_m3")) or 0.0,
                "project_address": str(row["project_address"])
                if row.get("project_address")
                else None,
                "geoportail_surface_m2": geo_surface if geo_surface and geo_surface > 0 else None,
                "year_built_min": row.get("year_built_min"),
                "year_built_max": row.get("year_built_max"),
            },
            "sources": [{"type": "sql_metrics", "project_id": project_id}],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    return sql_query
