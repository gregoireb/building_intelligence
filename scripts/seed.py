"""Seed helper for loading demo project context."""

from __future__ import annotations

from backend.db.database import create_chunk, create_project, get_connection, init_db
from backend.pipeline.connectors.geoportail_connector import GeoportailConnector


def main() -> None:
    conn = get_connection()
    init_db(conn)

    project_id = create_project(
        conn,
        name="Demo Luxembourg Building",
        description="Seeded project with Geoportail enrichment.",
        address="4 rue Albert Borschette, Luxembourg",
    )

    geo_result = GeoportailConnector("4 rue Albert Borschette, Luxembourg").run()
    for chunk in geo_result.chunks:
        create_chunk(
            conn,
            project_id=project_id,
            file_id=None,
            source_type=chunk.source_type.value,
            text=chunk.text,
            metadata=chunk.metadata,
        )

    print(f"Seed completed for project_id={project_id}.")
    print(f"Geoportail chunks: {len(geo_result.chunks)} (status={geo_result.status})")


if __name__ == "__main__":
    main()
