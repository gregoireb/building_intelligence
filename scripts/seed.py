"""Seed helper for loading reproducible demo sample data."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.db.database import (
    create_file,
    create_project,
    get_connection,
    list_chunks,
    list_pipeline_runs,
)
from backend.db.bootstrap import prepare_database
from backend.pipeline.orchestrator import ingest_file

SAMPLE_ROOT = REPO_ROOT / "data" / "samples"
PDF_SAMPLE_1 = SAMPLE_ROOT / "pdf" / "inspection_report_1.pdf"
PDF_SAMPLE_2 = SAMPLE_ROOT / "pdf" / "inspection_report_2.pdf"
IFC_SAMPLE = SAMPLE_ROOT / "ifc" / "building_sample.ifc"


def main() -> None:
    """Create one demo project and ingest bundled PDF/IFC samples."""
    prepare_database()
    conn = get_connection()

    try:
        project_id = create_project(
            conn,
            name="Residence Les Acacias - Demo",
            description="Seeded demo project with synthetic inspection reports and IFC model.",
            address="10 rue des Acacias, Luxembourg",
        )

        sample_files = [PDF_SAMPLE_1, PDF_SAMPLE_2, IFC_SAMPLE]
        run_summaries: list[dict[str, object]] = []

        for sample_path in sample_files:
            if not sample_path.exists():
                raise FileNotFoundError(f"Missing sample file: {sample_path}")

            file_id = create_file(
                connection=conn,
                project_id=project_id,
                filename=sample_path.name,
                file_type=sample_path.suffix.lower().lstrip("."),
                file_path=str(sample_path),
                status="pending",
            )
            result = asyncio.run(
                ingest_file(
                    project_id=project_id,
                    file_id=file_id,
                    file_path=sample_path,
                    conn=conn,
                )
            )
            run_summaries.append(
                {
                    "file": sample_path.name,
                    "status": result.get("status", "unknown"),
                    "chunks": int(result.get("chunk_count", 0)),
                    "error": result.get("error_msg", ""),
                }
            )

        total_chunks = len(list_chunks(conn, project_id=project_id))
        total_runs = list_pipeline_runs(conn, project_id=project_id)

        print(f"Seed completed for project_id={project_id}")
        print(f"Files ingested: {len(sample_files)}")
        print(f"Pipeline runs: {len(total_runs)}")
        print(f"Total chunks: {total_chunks}")
        print("Per-file summary:")
        for row in run_summaries:
            print(
                f"  - {row['file']}: status={row['status']}, chunks={row['chunks']}, "
                f"error={row['error'] or 'none'}"
            )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
