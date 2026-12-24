"""Carbon agent tool: embodied carbon aggregated by material."""

from __future__ import annotations

import json

from langchain_core.tools import BaseTool, tool

from backend.core.config import settings
from backend.modules.base import ToolContext
from backend.rag.tooling import ToolQuery, read_only_tool_tx


def carbon_summary_tool(ctx: ToolContext) -> BaseTool:
    conn, tenant, project_id = ctx.conn, ctx.tenant, ctx.project_id
    max_rows = int(settings.AGENT_TOOL_MAX_ROWS)

    @tool("carbon_summary", args_schema=ToolQuery)
    def carbon_summary(query: str) -> str:
        """Embodied carbon (A1-A3) by material, with the emission-factor datasets used and unmatched materials."""
        with read_only_tool_tx(conn, tenant):
            rows = conn.execute(
                """
                SELECT material, SUM(volume_m3) AS total_volume_m3, SUM(carbon_kgco2e) AS total_carbon_kgco2e,
                       string_agg(DISTINCT dataset_name || ' ' || dataset_version, '; ') AS datasets
                FROM carbon_reports
                WHERE project_id = %s AND status = 'matched'
                GROUP BY material
                ORDER BY total_carbon_kgco2e DESC
                LIMIT %s
                """,
                (project_id, max_rows),
            ).fetchall()
            unmatched = conn.execute(
                """
                SELECT material, count(*) AS elements
                FROM carbon_reports
                WHERE project_id = %s AND status <> 'matched'
                GROUP BY material
                ORDER BY elements DESC, material
                LIMIT %s
                """,
                (project_id, max_rows),
            ).fetchall()
        summary = [
            {
                "material": str(row["material"]),
                "total_volume_m3": float(row["total_volume_m3"] or 0.0),
                "total_carbon_kgco2e": float(row["total_carbon_kgco2e"]),
                "emission_factor_datasets": row["datasets"],
            }
            for row in rows
        ]
        response_payload = {
            "query": query,
            "scope": "A1-A3 (module D excluded)",
            "summary": summary,
            "unmatched_materials": [
                {"material": str(row["material"]), "elements": int(row["elements"])} for row in unmatched
            ],
            "note": "Materials without a usable emission factor have no carbon figure; they are listed, never estimated.",
            "sources": [
                {"type": "carbon_report", "material": item["material"]} for item in summary
            ],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    return carbon_summary
