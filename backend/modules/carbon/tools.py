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
        """Aggregate embodied carbon results by material from carbon_reports."""
        with read_only_tool_tx(conn, tenant):
            rows = conn.execute(
                """
                SELECT material, SUM(volume_m3) AS total_volume_m3, SUM(carbon_kgco2e) AS total_carbon_kgco2e
                FROM carbon_reports
                WHERE project_id = %s
                GROUP BY material
                ORDER BY total_carbon_kgco2e DESC
                LIMIT %s
                """,
                (project_id, max_rows),
            ).fetchall()
        summary = [
            {
                "material": str(row["material"]),
                "total_volume_m3": float(row["total_volume_m3"]),
                "total_carbon_kgco2e": float(row["total_carbon_kgco2e"]),
            }
            for row in rows
        ]
        response_payload = {
            "query": query,
            "summary": summary,
            "sources": [
                {"type": "carbon_report", "material": item["material"]} for item in summary
            ],
        }
        return json.dumps(response_payload, ensure_ascii=False)

    return carbon_summary
